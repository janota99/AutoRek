"""Fiscal aging policy applied AFTER matching; never changes a match or source amount."""
from __future__ import annotations

import re
from typing import Any

from .core import (
    CORR_DATE, FISCAL_LABEL, parse_fiscal_period, ReconciliationResult, valid_cents,
    PRIOR_PERIOD_CRITICAL_THRESHOLD, PRIOR_PERIOD_URGENT_THRESHOLD, WRITE_OFF_AFTER_PERIODS,
)
from ..duplicates import AMOUNT_CENTS

WRITE_OFF_CLASS = "Written Off"
URGENT_PRIOR_CLASS = "Urgent Prior Period"
CRITICAL_PRIOR_CLASS = "Critical Prior Period"
WRITE_OFF_POLICY_VERSION = "13-PERIOD-GT-3-v2-DATED-PRIOR-YEAR"


def exception_period(value: Any, reporting_period: Any, reporting_year: Any):
    """(period, year, age, classification). Yearless periods use the selected FY.

    Future, missing, or invalid periods do not establish eligibility. In
    particular, a yearless PD-13 during PD-01 is not presumed to be last FY.
    """
    try:
        year = int(reporting_year)
    except (ValueError, TypeError, OverflowError):
        return None, None, None, "Reporting Period Not Selected"
    if not 1900 <= year <= 2199:
        return None, None, None, "Reporting Period Not Selected"
    try:
        current = int(reporting_period)
    except (ValueError, TypeError, OverflowError):
        current = None
    # Accept the report's PD-xx notation as well as the existing parser's
    # Pxx / PDxx / bare numbers, with optional explicit fiscal year.
    if isinstance(value, str):
        value = re.sub(r"^(PD|P|PERIOD)\s*-\s*(?=\d)", r"\1", value.strip(), flags=re.I)
    period, source_year = parse_fiscal_period(value, year)
    if period is None or source_year is None:
        return None, None, None, "Unspecified Period - Review"
    if current is None or not 1 <= current <= 13:
        return period, source_year, None, "Reporting Period Not Selected"
    age = 13 * (year - source_year) + current - period
    classification = (
        WRITE_OFF_CLASS if age > WRITE_OFF_AFTER_PERIODS else
        CRITICAL_PRIOR_CLASS if age > PRIOR_PERIOD_CRITICAL_THRESHOLD else
        URGENT_PRIOR_CLASS if age > PRIOR_PERIOD_URGENT_THRESHOLD else
        "Prior Period" if age > 0 else
        "Current Period" if age == 0 else
        "Future Period - Review"
    )
    return period, source_year, age, classification


def label_prior_year_periods(qb, mapping, metadata) -> None:
    """Move a bare "12" or "13" to the prior fiscal year when its own date proves it.

    QuickBooks exports a period with no year, so in Period 3 last year's "12"
    would read as nine periods in the future. A yearless period later than the
    reporting period is relabelled only when the row is dated before EVERY dated
    row of the reporting period. Without that evidence it stays "Future Period -
    Review". Only the fiscal label changes; matching never reads it.
    """
    period_col = mapping.get("period")
    if not period_col or period_col not in qb.columns:
        return
    current, year = metadata.get("fiscal_period"), metadata.get("fiscal_year")
    aged = {idx: exception_period(value, current, year) for idx, value in qb[period_col].items()}
    current_dates = qb.loc[[idx for idx, (_, _, age, _) in aged.items() if age == 0], CORR_DATE].dropna()
    if current_dates.empty:
        return
    first_current_date, prior_year = current_dates.min(), int(year) - 1
    for idx, (period, source_year, age, _) in aged.items():
        if age is None or age >= 0 or source_year != int(year):
            continue
        # A value that follows whichever default year it is given states no year of its own.
        yearless = exception_period(qb.at[idx, period_col], current, prior_year)[1] == prior_year
        if yearless and qb.at[idx, CORR_DATE] < first_current_date:
            qb.at[idx, FISCAL_LABEL] = f"P{period:02d}-{prior_year}"


def source_period(qb, idx, period_col):
    """The row's period with its year settled (see label_prior_year_periods), else the source text."""
    label = qb.at[idx, FISCAL_LABEL]
    return qb.at[idx, period_col] if label == "Unspecified" else label


def writeoff_period_label(reporting_period: int, reporting_year: int) -> str:
    """One inclusive source-period cutoff label for the consolidated writeoff."""
    fiscal_index = int(reporting_year) * 13 + int(reporting_period) - 1
    cutoff_year, cutoff_period_zero = divmod(fiscal_index - WRITE_OFF_AFTER_PERIODS - 1, 13)
    label = f"PD-{cutoff_period_zero + 1:02d}"
    if cutoff_year != int(reporting_year):
        label += f"-{cutoff_year}"
    return f"{label} and earlier"


def writeoff_indexes(qb, unmatched, mapping, metadata) -> set[int]:
    """Only known-date TRUE_UNMATCHED rows with valid signed amounts qualify."""
    period_col = mapping.get("period")
    if not period_col or period_col not in qb.columns:
        return set()
    return {
        idx for idx in unmatched
        if valid_cents(qb.at[idx, AMOUNT_CENTS])
        and exception_period(
            source_period(qb, idx, period_col), metadata.get("fiscal_period"), metadata.get("fiscal_year")
        )[3] == WRITE_OFF_CLASS
    }


def result_writeoff_indexes(result: ReconciliationResult) -> set[int]:
    return writeoff_indexes(result.qb_work, result.unmatched_qb, result.qb_mapping, result.metadata)
