"""The central operations-workbook upload also offers built-in demo data, like Recon's uploaders."""
from datetime import date
from pathlib import Path

from streamlit.testing.v1 import AppTest

from apps.fifo_inventory import materials
from apps.fifo_inventory.fifo_layer_store import FIFOLayerStore
from apps.fifo_inventory.materials import MaterialMatcher
from apps.fifo_inventory.sample_data import build_operations_workbook_sample
from apps.fifo_inventory.user_inputs import PERIOD_12_OPENING_LAYERS, PRODUCTS
from apps.fifo_inventory.workbook_import import read_operations_workbook

from .test_workbook_import import CALENDAR, WINDOW


def _seeded_store():
    store = FIFOLayerStore(PRODUCTS)
    store.seed_opening_layers(PERIOD_12_OPENING_LAYERS)
    return store


def test_the_sample_workbook_reads_cleanly_through_the_real_importer():
    _name, data = build_operations_workbook_sample(_seeded_store(), 2026, 12, date(2026, 8, 29))
    result = read_operations_workbook(data, 2026, 12, MaterialMatcher(PRODUCTS, {}), WINDOW)
    assert result.problems == [] and result.receipt_errors == []
    assert result.ending is not None and result.ending.errors == []
    assert not result.receipts.empty and result.ending.matched == len(PRODUCTS)


def test_use_sample_data_fills_the_central_upload_and_keeps_close_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("FISCAL_SETTINGS_PATH", str(tmp_path / "fiscal.json"))
    monkeypatch.setattr(materials, "ALIASES_PATH", tmp_path / "aliases.json")
    at = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=180)
    at.session_state["suite_fiscal_loaded"] = True
    at.session_state["suite_fiscal_calendar"] = CALENDAR
    at.session_state["suite_fiscal_calendars"] = {CALENDAR.year: CALENDAR}
    at.session_state["suite_fiscal_verified"] = {CALENDAR.year}
    at.session_state["suite_fiscal_end"] = None
    at.session_state["fifo_fiscal_year"] = 2026
    at.session_state["fifo_fiscal_period"] = 12
    at.run()
    assert not at.exception
    next(b for b in at.button if b.key == "ops_workbook_upload_use_sample").click()
    at.run()
    assert not at.exception
    assert any("Demo data is loaded" in w.value for w in at.warning)
    assert any(m.label == "Purchases" for m in at.metric)
    assert not any(b.label.startswith("Close") and not b.disabled for b in at.button)
