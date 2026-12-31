"""Accounting-policy regression tests using synthetic transactions only."""
from dataclasses import replace
from datetime import date
import io

import pandas as pd
import pytest
from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries

from apps.recon.matching import build_reconciliation, build_fiscal_exception_summary, verify_result
from apps.recon.matching.review_decisions import (
    ACTION_EXCLUDE, ReviewDecision, ReviewDecisionError, apply_review_decisions, adjusted_je_amount,
)
from apps.recon.matching.writeoffs import exception_period, WRITE_OFF_CLASS
from apps.recon.workpapers import build_primary_workbook, build_legacy_workbook


def make_result(qb_mapping, inf_mapping, make_metadata, periods_amounts, period=12, year=2026, matched=False):
    rows = [{"PO": f"PX{i:04d}", "Invoice": f"IX{i:04d}", "Period": p, "Amount": a,
             "Qty": i + 1, "Customer": "Synthetic", "Date": "2026-01-01"}
            for i, (p, a) in enumerate(periods_amounts)]
    inf = [{"PO": "OTHER998", "Invoice": "OTHER998", "Period": period, "Amount": 999.99,
            "Customer": "Other", "Date": "2026-01-01"}]
    if matched:
        inf.append({k: v for k, v in rows[0].items() if k != "Qty"})
    return build_reconciliation(pd.DataFrame(rows), pd.DataFrame(inf), qb_mapping, inf_mapping,
                                make_metadata(fiscal_period=period, fiscal_year=year), year)


@pytest.mark.parametrize("source,current,year,age,classification", [
    ("PD-12", 12, 2026, 0, "Current Period"),
    ("PD-11", 12, 2026, 1, "Prior Period"),
    ("PD-10", 12, 2026, 2, "Urgent Prior Period"),
    ("PD-09", 12, 2026, 3, "Critical Prior Period"),
    ("PD-08", 12, 2026, 4, WRITE_OFF_CLASS),
    ("P13-2026", 1, 2027, 1, "Prior Period"),
    ("PD-11-2026", 1, 2027, 3, "Critical Prior Period"),
    ("PD-10-2026", 1, 2027, 4, WRITE_OFF_CLASS),
    ("1-2026", 1, 2027, 13, WRITE_OFF_CLASS),
    ("PD-13", 1, 2027, -12, "Future Period - Review"),
    ("P01-2028", 1, 2027, -13, "Future Period - Review"),
    ("unknown", 12, 2026, None, "Unspecified Period - Review"),
    (None, 12, 2026, None, "Unspecified Period - Review"),
    ("P01-2026", None, 2026, None, "Reporting Period Not Selected"),
])
def test_age_boundary(source, current, year, age, classification):
    assert exception_period(source, current, year)[2:] == (age, classification)


def test_signed_writeoffs_preserve_matching_and_source_population(qb_mapping, inf_mapping, make_metadata):
    result = make_result(qb_mapping, inf_mapping, make_metadata, [
        ("P03-2026", 1000.00),  # matched, never a writeoff
        ("P08-2026", 80.03),    # excluded positive
        ("P07-2026", -20.01),   # excluded credit, positive adjustment
        ("P09-2026", 45.09),    # exactly 3 periods
        ("P12-2026", 200.11),
        ("P13-2026", 10.00),    # future, not auto-written off
        (None, 5.00),           # unknown, not auto-written off
    ], matched=True)
    m = result.metrics
    assert m["Final Disposition - True Unmatched Rows"] == 6
    assert m["Current Period Writeoff Rows"] == 2
    assert m["Current Period Writeoff Amount"] == pytest.approx(60.02)
    assert m["Proposed JE Rows"] == 4
    assert m["Proposed JE Amount"] == pytest.approx(260.20)
    assert m["Final Disposition - True Unmatched Amount"] == pytest.approx(320.22)
    assert result.export_controls["Status"].eq("PASS").all()
    ledger = result.qb_dispositions.set_index("QBO Row ID")
    assert ledger.loc["QB-1", "Final Disposition"] == "MATCHED"
    assert ledger.loc["QB-2", "Final Disposition"] == "TRUE_UNMATCHED"
    assert ledger.loc["QB-2", "In Proposed JE"] == ledger.loc["QB-3", "In Proposed JE"] == "No"
    assert ledger.loc["QB-4", "In Proposed JE"] == "Yes"
    summary = build_fiscal_exception_summary(result).set_index("Fiscal Period")
    assert (summary["Period Classification"] == WRITE_OFF_CLASS).sum() == 1
    assert summary.loc["PD-08 and earlier", "Exception Count"] == 2
    assert summary.loc["PD-08 and earlier", "Gross Exception Amount"] == pytest.approx(60.02)
    assert summary.loc["PD-08 and earlier", "Writeoff Adjustment"] == pytest.approx(-60.02)
    assert summary.loc["PD-08 and earlier", "Exceptions to Accrue"] == 0
    assert summary.loc["PD-09", "Period Classification"] == "Critical Prior Period"
    assert summary["Exceptions to Accrue"].sum() == pytest.approx(m["Proposed JE Amount"])
    with pytest.raises(ReviewDecisionError, match="cannot exclude twice"):
        apply_review_decisions(result, [ReviewDecision("QB-2", ACTION_EXCLUDE, date(2026, 12, 1), "Test", "S1")])
    reviewed = apply_review_decisions(result, [ReviewDecision("QB-4", ACTION_EXCLUDE, date(2026, 12, 1), "Test", "S1")])
    assert adjusted_je_amount(reviewed) == pytest.approx(215.11)
    assert verify_result(reviewed)["Status"].eq("PASS").all()
    assert verify_result(replace(result, metrics={**m, "Current Period Writeoff Amount": 0}))["Status"].eq("FAIL").any()


def test_summary_orders_period_classes_and_combines_only_writeoffs(qb_mapping, inf_mapping, make_metadata):
    result = make_result(qb_mapping, inf_mapping, make_metadata, [
        ("PD-07", 10.00), ("PD-09", 20.00), ("PD-12", 40.00),
        ("PD-08", 15.00), ("PD-11", 30.00), ("PD-10", 25.00),
    ])
    summary = build_fiscal_exception_summary(result)
    assert summary["Fiscal Period"].tolist() == [
        "PD-12", "PD-11", "PD-10", "PD-09", "PD-08 and earlier",
    ]
    assert summary["Period Classification"].tolist() == [
        "Current Period", "Prior Period", "Urgent Prior Period",
        "Critical Prior Period", "Written Off",
    ]
    assert summary["Exception Count"].tolist() == [1, 1, 1, 1, 2]
    assert summary["Writeoff Adjustment"].tolist() == [0, 0, 0, 0, -25.00]
    assert summary["Exceptions to Accrue"].tolist() == [40.00, 30.00, 25.00, 20.00, 0]
    assert result.metrics["Proposed JE Amount"] == 115.00
    assert result.export_controls["Status"].eq("PASS").all()


def test_both_exports_exclude_writeoffs_and_preserve_detail(qb_mapping, inf_mapping, make_metadata):
    result = make_result(qb_mapping, inf_mapping, make_metadata, [
        ("P06-2026", 111.23), ("P08-2026", -11.11), ("P09-2026", 44.44), ("P12-2026", 100.01),
    ])
    wb = load_workbook(io.BytesIO(build_primary_workbook(result)))
    ws = wb["Unresolved Exceptions"]
    table = ws.tables["QuickBooksExceptions"]
    c1, r1, c2, r2 = range_boundaries(table.ref)
    rows = list(ws.iter_rows(min_row=r1, max_row=r2, min_col=c1, max_col=c2, values_only=True))
    amount_col = rows[0].index("Amount")
    assert [r[amount_col] for r in rows[1:-1]] == [44.44, 100.01]
    wo_title = next(c.row for c in ws["A"] if str(c.value).startswith("CURRENT WRITEOFF |"))
    writeoff_headers = [c.value for c in ws[wo_title + 2]]
    row_id_col = writeoff_headers.index("Writeoff Row ID") + 1
    adjustment_col = writeoff_headers.index("Writeoff Adjustment") + 1
    assert ws.cell(wo_title + 3, row_id_col).value == "QB-1"
    assert ws.cell(wo_title + 3, adjustment_col).value == pytest.approx(-111.23)
    assert ws.cell(wo_title + 4, adjustment_col).value == pytest.approx(11.11)
    assert ws.cell(wo_title + 3, row_id_col).hyperlink is not None
    fiscal_header = next(c.row for c in ws["B"] if c.value == "Period Classification")
    summary_wo_rows = [r for r in ws.iter_rows(min_row=fiscal_header + 1) if r[1].value == "Written Off"]
    assert len(summary_wo_rows) == 1
    summary_wo = summary_wo_rows[0]
    assert summary_wo[0].value == "PD-08 and earlier"
    assert summary_wo[2].value == 2
    assert summary_wo[5].value == pytest.approx(-100.12)
    assert summary_wo[6].value == 0
    summary_total = next(c.row for c in ws["A"] if c.value == "TOTAL EXCEPTIONS")
    assert ws.cell(summary_total, 5).value == pytest.approx(244.57)
    assert ws.cell(summary_total, 6).value == pytest.approx(-100.12)
    assert ws.cell(summary_total, 7).value == pytest.approx(144.45)
    # Journal entry formulas depend exclusively on the eligible table, preserving live reviewer exclusions.
    je_title = next(c.row for c in ws["A"] if str(c.value).startswith("PROPOSED JOURNAL ENTRY"))
    debit = ws.cell(je_title + 3, 4).value
    credit = ws.cell(je_title + 3, 5).value
    assert debit.startswith("=MAX(0,ROUND(") and credit.startswith("=MAX(0,-ROUND(")
    assert "QuickBooksExceptions[Amount]" in debit and "QuickBooksExceptions[Amount]" in credit

    posting = wb["Posting Summary"]
    kpi = next(c for row in posting.iter_rows() for c in row if c.value == "JE Support (True Unmatched)")
    wo = next(c for row in posting.iter_rows() for c in row if c.value == "Written Off")
    assert posting.cell(kpi.row + 1, kpi.column).value == 2
    assert posting.cell(kpi.row + 2, kpi.column).value == pytest.approx(144.45)
    assert posting.cell(wo.row + 2, wo.column).value == pytest.approx(100.12)   # source gross tie-out
    deduction_row = next(c.row for c in posting["A"] if c.value == "Written Off (signed adjustment)")
    assert posting.cell(deduction_row, 6).value == pytest.approx(-100.12)
    engine_row = next(c.row for c in posting["A"] if str(c.value).startswith("Engine Proposed JE"))
    assert posting.cell(engine_row, 6).value == pytest.approx(144.45)
    legacy = load_workbook(io.BytesIO(build_legacy_workbook(result)))["Exceptions"]
    legacy_total = next(c.row for c in legacy["A"] if c.value == "TOTAL EXCEPTIONS")
    assert legacy.cell(legacy_total, 7).value == pytest.approx(144.45)


def test_all_writeoffs_no_accrual_and_unselected_period_has_no_writeoffs(qb_mapping, inf_mapping, make_metadata):
    aged = [("P01-2026", 80.25), ("P02-2026", -30.10)]
    result = make_result(qb_mapping, inf_mapping, make_metadata, aged)
    assert result.metrics["Proposed JE Amount"] == 0
    assert result.metrics["Proposed JE Rows"] == 0
    assert result.metrics["Current Period Writeoff Rows"] == 2
    workbook = load_workbook(io.BytesIO(build_primary_workbook(result)))
    # Zero eligible rows: no table at all. Excel drops a header-and-total-only table and breaks its formulas.
    assert "QuickBooksExceptions" not in workbook["Unresolved Exceptions"].tables
    unselected = make_result(qb_mapping, inf_mapping, make_metadata, aged, period=None)
    assert unselected.metrics["Current Period Writeoff Rows"] == 0
    assert unselected.metrics["Proposed JE Amount"] == pytest.approx(50.15)


def test_previous_fiscal_year_not_collapsed_with_current_period(qb_mapping, inf_mapping, make_metadata):
    result = make_result(qb_mapping, inf_mapping, make_metadata, [
        ("P01-2026", 90.12), ("P01-2027", 10.23), ("P11-2026", 50.11), ("P10-2026", 20.05)
    ], period=1, year=2027)
    summary = build_fiscal_exception_summary(result).set_index("Fiscal Period")
    assert summary.loc["PD-10-2026 and earlier", "Period Classification"] == WRITE_OFF_CLASS
    assert summary.loc["PD-10-2026 and earlier", "Exception Count"] == 2
    assert summary.loc["PD-01", "Period Classification"] == "Current Period"
    assert summary.loc["PD-11-2026", "Period Classification"] == "Critical Prior Period"
    assert result.metrics["Proposed JE Amount"] == pytest.approx(60.34)


def test_old_duplicate_and_review_hold_are_not_counted_as_writeoffs(qb_mapping, inf_mapping, make_metadata):
    def row(po, amount):
        return {"PO": po, "Invoice": po, "Period": "P01-2026", "Amount": amount,
                "Qty": 1, "Customer": "Synthetic", "Date": "2026-01-01"}
    qb = pd.DataFrame([row("DUP123", 60.00), row("DUP123", 60.00), row("HOLD456", 80.00), row("CUR789", 125.00)])
    qb.loc[3, "Period"] = "P12-2026"
    inf = pd.DataFrame([row("HOLD456", 70.00)])
    result = build_reconciliation(qb, inf, qb_mapping, inf_mapping, make_metadata(fiscal_period=12), 2026)
    m = result.metrics
    assert m["Final Disposition - Duplicate Excluded Rows"] == 1
    assert m["Final Disposition - Review Hold Rows"] == 1
    assert m["Current Period Writeoff Rows"] == 1
    assert m["Current Period Writeoff Amount"] == 60.00
    assert m["Proposed JE Amount"] == 125.00
    assert result.export_controls["Status"].eq("PASS").all()


def test_writeoff_changes_accrual_sign_without_flipping_source_amounts(qb_mapping, inf_mapping, make_metadata):
    result = make_result(qb_mapping, inf_mapping, make_metadata, [("P01-2026", 200), ("P12-2026", -40.75)])
    assert result.metrics["Final Disposition - True Unmatched Amount"] == 159.25
    assert result.metrics["Proposed JE Amount"] == -40.75
    wb = load_workbook(io.BytesIO(build_primary_workbook(result)))
    ws = wb["Unresolved Exceptions"]
    title = next(c.row for c in ws["A"] if str(c.value).startswith("PROPOSED JOURNAL ENTRY"))
    assert ws.cell(title + 3, 4).value.startswith("=MAX(0,ROUND(")
    assert ws.cell(title + 3, 5).value.startswith("=MAX(0,-ROUND(")
    assert ws.cell(title + 4, 4).value == ws.cell(title + 3, 5).value
    assert ws.cell(title + 4, 5).value == ws.cell(title + 3, 4).value


def _dated_result(qb_mapping, inf_mapping, make_metadata, rows):
    frame = pd.DataFrame([{"PO": f"PX{i:04d}", "Invoice": f"IX{i:04d}", "Period": p, "Amount": a, "Qty": 1,
                           "Customer": "Synthetic", "Date": d} for i, (p, a, d) in enumerate(rows)])
    inf = pd.DataFrame([{"PO": "OTHER998", "Invoice": "OTHER998", "Period": 3, "Amount": 999.99,
                         "Customer": "Other", "Date": "2026-12-01"}])
    return build_reconciliation(frame, inf, qb_mapping, inf_mapping,
                                make_metadata(fiscal_period=3, fiscal_year=2027), 2027)


def test_yearless_periods_from_last_year_are_aged_by_their_dates(qb_mapping, inf_mapping, make_metadata):
    """QuickBooks writes last year's Period 12 as a bare 12; in Period 3 it is four periods old, not nine ahead."""
    result = _dated_result(qb_mapping, inf_mapping, make_metadata, [
        (3, 100.00, "11/28/2026"), (12, 20.00, "08/27/2026"), ("PD-13", 30.00, "09/28/2026"),
        (12, 7.00, None),                 # no date, no evidence
        (13, 5.00, "12/15/2026"),         # dated inside the reporting period
        ("P12-2027", 3.00, "08/27/2026"), # the source states its year
    ])
    ledger = result.qb_dispositions.set_index("QBO Row ID")["In Proposed JE"]
    assert list(ledger) == ["Yes", "No", "Yes", "Yes", "Yes", "Yes"]
    assert result.metrics["Current Period Writeoff Amount"] == pytest.approx(20.00)
    summary = build_fiscal_exception_summary(result)
    counts = summary.groupby("Period Classification")["Exception Count"].sum()
    assert counts[WRITE_OFF_CLASS] == 1
    assert counts["Critical Prior Period"] == 1
    assert counts["Future Period - Review"] == 3
    assert result.export_controls["Status"].eq("PASS").all()


def test_no_formula_names_a_table_that_was_not_written(qb_mapping, inf_mapping, make_metadata):
    """Excel drops a table with no data row, and every formula naming it (the AC001 entry included) becomes #REF!."""
    no_holds = _dated_result(qb_mapping, inf_mapping, make_metadata, [(3, 100.00, "11/28/2026")])
    nothing_open = make_result(qb_mapping, inf_mapping, make_metadata, [("P12-2026", 50.00)], matched=True)
    for result in (no_holds, nothing_open):
        assert result.metrics["Final Disposition - Review Hold Rows"] == 0
        wb = load_workbook(io.BytesIO(build_primary_workbook(result)))
        tables = {name: ref for ws in wb for name, ref in ws.tables.items()}
        assert "ReviewHolds" not in tables
        for ws in wb:
            for table in ws.tables.values():
                _, first, _, last = range_boundaries(table.ref)
                assert last - first - (table.totalsRowCount or 0) >= 1, table.displayName
            for row in ws.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        for name in ("ReviewHolds", "QuickBooksExceptions"):
                            assert name not in cell.value or name in tables, (ws.title, cell.coordinate)
