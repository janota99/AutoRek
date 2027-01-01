"""Calendar-month scope for sales tax review (no Streamlit dependencies)."""

from datetime import date, timedelta

import pandas as pd


def previous_reporting_month(today: date) -> date:
    """First day of the previous calendar month, including January rollover."""
    return (today.replace(day=1) - timedelta(days=1)).replace(day=1)


def month_bounds(reporting_month: date) -> tuple[date, date]:
    """Inclusive beginning and exclusive end of a selected calendar month."""
    start = reporting_month.replace(day=1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start, end


def invoice_date_column(df: pd.DataFrame):
    """The real Infinium extract uses VDEDT8; the synthetic template uses Invoice Date.

    Do not infer dates from a column position: B is the vendor name in a real
    extract, and K is the fiscal period in the sample template.
    """
    headers = {str(c).strip().casefold(): c for c in df.columns}
    for name in ("vdedt8", "invoice date"):
        if name in headers:
            return headers[name]
    raise ValueError("Source Transactions: no VDEDT8 or Invoice Date column was found. "
                     "An invoice date is required for calendar-month reporting.")


def parse_invoice_dates(values: pd.Series) -> pd.Series:
    """Parse native/ISO dates and Infinium MDDYYYY/MMDDYYYY numeric dates.

    Explicit formats avoid interpreting an Excel number as nanoseconds or
    guessing a year/month/day order. Invalid calendar dates remain NaT.
    """
    raw = values.astype("string").str.strip()
    numeric = raw.str.replace(r"\.0+$", "", regex=True)
    compact = numeric.str.fullmatch(r"\d{7,8}", na=False)
    iso = raw.str.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?)?", na=False)
    result = pd.Series(pd.NaT, index=values.index, dtype="datetime64[ns]")
    result.loc[compact] = pd.to_datetime(numeric.loc[compact].str.zfill(8), format="%m%d%Y", errors="coerce")
    result.loc[iso] = pd.to_datetime(raw.loc[iso], format="ISO8601", errors="coerce")
    return result.dt.normalize()
