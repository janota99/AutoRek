"""Calendar scope and credit routing, exercised independently of Streamlit."""
from datetime import date, datetime
import unittest

import pandas as pd
from openpyxl import load_workbook

from apps.sales_tax.cleanup import compute_input_fingerprint, input_digests, process_transactions
from apps.sales_tax.excel_output import build_workbook, group_output_sheets
from apps.sales_tax.reporting import invoice_date_column, month_bounds, parse_invoice_dates, previous_reporting_month


HEADERS = ["VHVEND", "VENAME", "VHINVN", "VDPO", "ACCTTEST", "COSTTEST", "VDHAMT",
           "VDEXMN", "VDEXYR", "VDVEND", "VDEDT8"]
MAP = pd.DataFrame([
    ["1", "A", "", "Taxable", ""],
    ["2", "B", "", "Tax Exempt", ""],
    ["3", "C", "", "Needs Review", ""],
    ["4", "D", "", "Freight", ""],
], columns=["Vendor ID", "Vendor Name", "Notes", "Taxability", "Grouping"])
TB = pd.DataFrame([["1", "Supplies", "001-12300-600000-000"]],
                  columns=["Company", "Account Name", "Account"])


def source(*rows):
    """Rows are (vendor, unique invoice, amount, invoice date, code)."""
    return pd.DataFrame([[v, f"Vendor {v}", i, "", 600000, 12300, a, 12, 2026, c, d]
                         for v, i, a, d, c in rows], columns=HEADERS)


class ReportingAndCreditsTests(unittest.TestCase):
    def test_previous_month_and_leap_year_boundaries(self):
        self.assertEqual(previous_reporting_month(date(2027, 1, 1)), date(2026, 12, 1))
        self.assertEqual(previous_reporting_month(date(2026, 12, 31)), date(2026, 11, 1))
        self.assertEqual(month_bounds(date(2028, 2, 10)), (date(2028, 2, 1), date(2028, 3, 1)))

    def test_compact_iso_and_native_dates_are_parsed_without_guessing(self):
        parsed = parse_invoice_dates(pd.Series([
            8012026, "08312026", 9012026.0, "2026-08-11", datetime(2026, 8, 15, 12),
            "02302026", "", None, 12, "not a date", "2026-02-30"
        ]))
        self.assertEqual(parsed.iloc[:5].dt.strftime("%Y-%m-%d").tolist(),
                         ["2026-08-01", "2026-08-31", "2026-09-01", "2026-08-11", "2026-08-15"])
        self.assertTrue(parsed.iloc[5:].isna().all())

    def test_column_resolution_distinguishes_sample_from_real_file(self):
        self.assertEqual(invoice_date_column(pd.DataFrame(columns=HEADERS)), "VDEDT8")
        self.assertEqual(invoice_date_column(pd.DataFrame(columns=["Vendor", "Invoice Date", "Period"])),
                         "Invoice Date")
        with self.assertRaisesRegex(ValueError, "no VDEDT8 or Invoice Date"):
            invoice_date_column(pd.DataFrame(columns=["Vendor Name", "Period"]))

    def test_month_scope_precedes_deduplication_and_reconciles(self):
        s = source(("1", "same", 40, 7312026, "1"), ("1", "same", 25, 8012026, "1"),
                   ("2", "end", 10, 8312026, "2"), ("3", "later", -5, 9012026, "3"),
                   ("1", "same", 9, 8022026, "1"), ("1", "prefix", 5, "", "A"),
                   ("9", "excluded", 7, "", "9"))
        result, flags, stats, removed = process_transactions(s, MAP, TB, ["9"],
                                                           reporting_month=date(2026, 8, 1))
        self.assertEqual(result["VHINVN"].tolist(), ["same", "end"])
        self.assertEqual(result["VDHAMT"].tolist(), [25, 10])
        self.assertEqual(stats["outside_month_rows_deleted"], 2)
        self.assertEqual(stats["outside_month_amount_total"], 35)
        self.assertEqual(stats["duplicate_rows_deleted"], 1)
        self.assertEqual(stats["control_difference"], 0)
        self.assertEqual(len(result) + len(removed), len(s))
        duplicate = removed.loc[removed["Removal Reason"] == "Duplicate transaction ID"].iloc[0]
        self.assertEqual(duplicate["Retained Row (Duplicate)"], "3")
        self.assertEqual(removed["Removal Reason"].value_counts()["Invoice date outside reporting month"], 2)

    def test_invalid_eligible_date_blocks_run_instead_of_disappearing(self):
        s = source(("1", "valid", 10, 8012026, "1"), ("2", "invalid", 5, "", "2"))
        with self.assertRaisesRegex(ValueError, r"invoice date in VDEDT8 at row\(s\) \[3\]"):
            process_transactions(s, MAP, TB, [], reporting_month=date(2026, 8, 1))

    def test_a_month_with_no_transactions_is_auditable(self):
        s = source(("1", "first", 10, 8012026, "1"), ("2", "second", -6, 8312026, "2"))
        result, flags, stats, removed = process_transactions(s, MAP, TB, [],
                                                           reporting_month=date(2026, 9, 1))
        self.assertTrue(result.empty)
        self.assertEqual(stats["outside_month_rows_deleted"], 2)
        self.assertEqual(stats["control_difference"], 0)
        self.assertEqual(len(removed), 2)
        buf, _ = build_workbook(result, flags, removed)
        self.assertEqual(load_workbook(buf).sheetnames, ["All Transactions", "Removed Transactions"])

    def test_credits_move_only_from_the_three_requested_categories(self):
        s = source(("1", "tax-credit", -12, 8012026, "1"), ("1", "tax-charge", 25, 8012026, "1"),
                   ("2", "exempt-credit", -15, 8012026, "2"),
                   ("3", "review-credit", -8, 8012026, "3"), ("3", "review-zero", 0, 8012026, "3"),
                   ("4", "freight-credit", -3, 8012026, "4"), ("9", "new-credit", -4, 8012026, "9"))
        result, flags, stats, removed = process_transactions(s, MAP, TB, [],
                                                           reporting_month=date(2026, 8, 1))
        groups = group_output_sheets(result, flags)
        self.assertEqual(groups["CREDITS"]["VHINVN"].tolist(),
                         ["tax-credit", "exempt-credit", "review-credit"])
        self.assertEqual(groups["CREDITS"]["Original Worksheet"].tolist(),
                         ["TAXABLE", "TAXEXEMPT", "NEEDSREVIEW"])
        self.assertEqual(groups["TAXABLE"]["VHINVN"].tolist(), ["tax-charge"])
        self.assertTrue(groups["TAXEXEMPT"].empty)
        self.assertEqual(groups["NEEDSREVIEW"]["VHINVN"].tolist(), ["review-zero"])
        self.assertEqual(groups["FREIGHT"]["VDHAMT"].tolist(), [-3])
        self.assertEqual(groups["New Vendors"]["VDHAMT"].tolist(), [-4])
        self.assertEqual(sum(len(g) for g in groups.values()), len(result))
        self.assertEqual(sum(g["VDHAMT"].sum() for g in groups.values()), result["VDHAMT"].sum())
        self.assertNotIn("Original Worksheet", result.columns)
        self.assertEqual(stats["control_difference"], 0)
        buf, _ = build_workbook(result, flags, removed)
        wb = load_workbook(buf)
        self.assertEqual(wb["All Transactions"].max_row, len(result) + 1)
        self.assertEqual(wb["CREDITS"]["P1"].value, "Original Worksheet")
        self.assertEqual(wb["CREDITS"]["P2"].value, "TAXABLE")
        self.assertEqual(wb["CREDITS"]["G5"].value, "=SUM(G2:G4)")

    def test_sample_exempt_alias_routes_to_credits(self):
        frame = pd.DataFrame({"Taxability": ["Exempt", "Taxable"], "Amount": [-10, 10]})
        groups = group_output_sheets(frame, pd.Series([False, False]))
        self.assertEqual(groups["CREDITS"]["Original Worksheet"].tolist(), ["EXEMPT"])

    def test_reporting_scope_changes_fingerprint_and_input_digests(self):
        args = (b"s", b"m", "tb", [], "right")
        aug, sep = date(2026, 8, 1), date(2026, 9, 1)
        self.assertNotEqual(compute_input_fingerprint(*args, reporting_month=aug),
                            compute_input_fingerprint(*args, reporting_month=sep))
        self.assertEqual(input_digests(*args, reporting_month=aug)["Reporting month"], "2026-08")


if __name__ == "__main__":
    unittest.main()
