"""The front landing page: its example numbers tie out, it renders, and the purchase sequence runs end to end."""
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from apps import landing_data as data

ROOT = Path(__file__).resolve().parents[2]
LANDING = str(ROOT / "apps" / "landing.py")


# --- the example numbers ----------------------------------------------------------------------------------------------

def test_reconciliation_example_accounts_for_every_row():
    r = data.reconcile()
    qb_ids = {q for q, *_ in r["matched"]} | {e[0] for e in r["exceptions"] if e[0]}
    inf_ids = {i for _, i, *_ in r["matched"]} | {e[1] for e in r["exceptions"] if e[1]}
    assert qb_ids == {row[0] for row in data.QB_ROWS}
    assert inf_ids == {row[0] for row in data.INF_ROWS}
    assert (len(r["matched"]), len(r["exceptions"])) == (6, 3)


def test_a_near_miss_is_never_matched():
    """Exact-cent rule: the $27.00 difference stays an open item, it is not matched as the closest candidate."""
    r = data.reconcile()
    assert all(m[3] != "48270" for m in r["matched"])
    assert any("differs by $27.00" in e[5] for e in r["exceptions"])


def test_fifo_example_ties_out_and_uses_oldest_layers_first():
    f = data.fifo()
    assert f["cost_of_usage"] + f["ending_value"] == f["available_value"]
    assert [u[0] for u in f["usage"]] == ["Opening (P11 ending)", "Receipt R-1"]
    assert f["usage"][0][1] == 4000                       # the opening layer is used up before R-1 is touched
    assert f["ending_units"] == sum(layer[1] for layer in data.LAYERS) - data.UNITS_USED
    assert (f["cost_of_usage"], f["ending_value"]) == (138500, 147500)


def test_transaction_review_control_is_zero():
    v = data.review()
    assert v["control_diff"] == 0
    assert sum(len(q) for q in v["queues"].values()) == v["rows"]


def test_sample_downloads_are_csv_with_the_rows_shown_on_the_page():
    exceptions = data.report_csv("exceptions").decode().splitlines()
    assert exceptions[0] == "QuickBooks Row,Infinium Row,Customer,PO,Amount,Why it is open"
    assert len(exceptions) == 1 + 3
    assert any("5425.10" in line for line in exceptions)
    assert len(data.report_csv("transactions").decode().splitlines()) == 1 + len(data.TXN_ROWS)
    with pytest.raises(KeyError):
        data.report_csv("nope")


# --- the page ---------------------------------------------------------------------------------------------------------------

def _run() -> AppTest:
    at = AppTest.from_file(LANDING, default_timeout=60)
    at.run()
    assert not at.exception, at.exception
    return at


def _button(at, label):
    return next(b for b in at.button if b.label == label)


def test_landing_page_shows_every_section_and_the_three_purchase_buttons():
    at = _run()
    labels = {b.label for b in at.button}
    assert {"Preview Report", "Choose Starter", "Choose Professional", "Contact Sales"} <= labels
    assert len(at.get("download_button")) == 3


def _field(at, label):
    return next(t for t in at.text_input if t.label == label)       # the create-account tab renders first


def _create_account(at, username="test.accountant"):
    for label, value in (("First name", "Test"), ("Last name", "Accountant"), ("Work email", "test@example.com"),
                         ("Login name", username), ("Password", "correct-horse-42"), ("Confirm password", "correct-horse-42")):
        _field(at, label).set_value(value)
    _button(at, "Continue to two-factor setup").click().run()


def test_purchase_sequence_runs_from_plan_to_onboarding():
    from shared import billing
    at = _run()
    _button(at, "Choose Professional").click().run()
    assert not at.exception and at.session_state["pp_l_step"] == 2           # review and total
    _button(at, "Continue to account").click().run()
    assert at.session_state["pp_l_step"] == 3                                 # account

    # A weak password is refused before anything is created.
    for label, value in (("First name", "Test"), ("Last name", "Accountant"), ("Work email", "test@example.com"),
                         ("Login name", "test.accountant"), ("Password", "short"), ("Confirm password", "short")):
        _field(at, label).set_value(value)
    _button(at, "Continue to two-factor setup").click().run()
    assert "pp_l_pending" not in at.session_state and at.error

    _create_account(at)
    pending = at.session_state["pp_l_pending"]                               # waiting for its first authenticator code
    assert "correct-horse-42" not in str(pending) and pending["hash"]        # only a salted hash is kept
    _field(at, "6-digit code from the app").set_value("000000")
    _button(at, "Verify and create account").click().run()
    assert at.session_state["pp_l_step"] == 3 and "pp_l_account" not in at.session_state   # wrong code: not created
    _field(at, "6-digit code from the app").set_value(billing.totp_now(pending["totp_secret"]))
    _button(at, "Verify and create account").click().run()
    assert at.session_state["pp_l_step"] == 4                                 # simulated checkout
    assert at.session_state["pp_l_account"]["username"] == "test.accountant"

    secret = at.session_state["pp_l_account"]["totp_secret"]

    def fill(card, otp):
        for label, value in (("Name on card", "Test Accountant"), ("Card number", card), ("Expiration date (MM/YY)", "12/99"),
                             ("Security code (CVC)", "123"), ("Street address", "1 Main St"), ("City", "Chicago"),
                             ("State / region", "IL"), ("ZIP / postal code", "60601"), ("6-digit code from your authenticator app", otp)):
            _field(at, label).set_value(value)
        _button(at, "Place order (demo)").click().run()

    fill("4242 4242 4242 4241", billing.totp_now(secret))                     # bad card number: refused
    assert at.session_state["pp_l_step"] == 4 and "pp_register" not in at.session_state
    fill("4242 4242 4242 4242", "000000")                                     # good card, wrong authentication code: refused
    assert at.session_state["pp_l_step"] == 4 and "pp_register" not in at.session_state
    fill("4242 4242 4242 4242", billing.totp_now(secret))
    assert at.session_state["pp_l_step"] == 5                                 # confirmation
    entry = at.session_state["pp_register"][-1]
    assert entry["status"] == "Demo: not charged" and entry["total"] == 10660
    assert entry["method"] == "Visa ending 4242"                              # brand and last four only
    assert "4242 4242" not in str(at.session_state["pp_register"])


def test_checkout_needs_a_complete_billing_address():
    from shared import billing
    at = AppTest.from_file(LANDING, default_timeout=60)
    secret = billing.new_totp_secret()
    at.session_state["pp_l_plan"] = "starter"
    at.session_state["pp_l_account"] = {"name": "T A", "first": "T", "email": "t@example.com", "totp_secret": secret, "totp_enrolled": True}
    at.session_state["pp_l_step"] = 4
    at.run()
    assert not at.exception, at.exception
    for label, value in (("Name on card", "T A"), ("Card number", "4242 4242 4242 4242"), ("Expiration date (MM/YY)", "12/99"),
                         ("Security code (CVC)", "123"), ("6-digit code from your authenticator app", billing.totp_now(secret))):
        _field(at, label).set_value(value)                                    # address left blank
    _button(at, "Place order (demo)").click().run()
    assert at.session_state["pp_l_step"] == 4 and any("billing street" in e.value for e in at.error)


def test_onboarding_needs_every_field_mapped_and_offers_the_workspace():
    # A fresh AppTest: it cannot rerun after the in-form rerun above, which leaves the submitted form in its tree.
    at = AppTest.from_file(LANDING, default_timeout=60)
    at.session_state["pp_l_plan"] = "professional"
    at.session_state["pp_l_account"] = {"name": "Test Accountant", "email": "test@example.com"}
    at.session_state["pp_l_step"] = 5
    at.session_state["pp_register"] = [{"cycle": "Monthly", "total": 10825}]
    at.run()
    assert not at.exception, at.exception
    _button(at, "Set Up Your First Workflow").click().run()
    assert at.session_state["pp_l_step"] == 6
    assert not _button(at, "Enter the workspace").disabled
    next(s for s in at.selectbox if s.key != "pp-l-roi-plan").select("(not mapped)").run()   # the first mapping field
    assert _button(at, "Enter the workspace").disabled


def test_sign_in_needs_an_account_created_in_this_session():
    at = _run()
    _button(at, "Choose Starter").click().run()
    _button(at, "Continue to account").click().run()
    at.text_input(key="pp-l-signin-login").set_value("nobody")
    at.text_input(key="pp-l-signin-pw").set_value("whatever-123456")
    at.text_input(key="pp-l-signin-otp").set_value("123456")
    _button(at, "Sign in").click().run()
    assert at.session_state["pp_l_step"] == 3 and any("not right" in e.value for e in at.error)


def test_enterprise_is_a_contact_form_not_a_purchase():
    at = _run()
    _button(at, "Contact Sales").click().run()
    assert not at.exception
    assert "pp_l_plan" not in at.session_state


def test_enter_the_workspace_opens_the_chosen_tool_with_its_sample_data():
    # Through app.py, so the pages are registered the way st.switch_page needs them.
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=90)
    at.session_state["pp_l_plan"] = "professional"
    at.session_state["pp_l_account"] = {"name": "Test Accountant", "email": "test@example.com"}
    at.session_state["pp_l_step"] = 6
    at.run()
    assert not at.exception, at.exception
    _button(at, "Enter the workspace").click().run()
    assert not at.exception, at.exception
    # AppTest exposes single query-parameter values as a list in older
    # Streamlit releases and a scalar string in newer ones. Require the
    # same exact parameter and value in either representation.
    assert dict(at.query_params) in ({"demo": ["1"]}, {"demo": "1"})


# --- one product language across the landing page, pricing, and workspace ------------------------------------------------

def test_solution_names_match_the_registry_pricing_and_the_demo_banner():
    from shared.layout import APPS
    registry = {a.url_path: a for a in APPS}
    for solution in data.SOLUTIONS:
        app = registry[solution.app_path]
        assert app.title == solution.name                      # nav bar, Dashboard card, pricing, landing: one name
        assert app.icon == f":material/{solution.icon}:"       # and one icon


def test_pricing_never_lists_a_planned_or_prototype_capability_as_included():
    from apps.sales_page import TIERS, _feature_li
    risky = ("session history", "api integrations", "audit logs", "multi-user", "invoice lifecycle hub")
    for tier in TIERS:
        for feature in tier.features:
            if any(word in feature.lower() for word in risky):
                assert feature.startswith(("Planned: ", "Prototype: ")), feature
                assert 'class="pp-tag"' in _feature_li(feature)


def test_landing_has_one_header_and_no_second_logo():
    at = _run()
    page = "".join(h.proto.body for h in at.get("html"))
    assert 'class="pp-l-nav"' in page and 'class="pp-l-logo"' not in page
    assert "settle" not in page.lower()


def _banner_app():
    import streamlit as st
    from apps import demo_banner
    demo_banner.render(st.session_state["_path"])


def _banner(path, demo):
    at = AppTest.from_function(_banner_app, default_timeout=30)
    at.session_state["_path"] = path
    if demo:
        at.query_params["demo"] = "1"
    at.run()
    assert not at.exception, at.exception
    return at


def test_demo_banner_names_the_solution_and_offers_a_way_back():
    at = _banner("recon", demo=True)
    html_blocks = " ".join(h.proto.body for h in at.get("html"))
    assert "Data Reconciliation Studio" in html_blocks and "QuickBooks and Infinium" in html_blocks
    assert any(b.label == "Back to solutions" for b in at.button)


def test_demo_banner_stays_away_without_demo_mode_or_for_other_pages():
    assert not _banner("recon", demo=False).get("html")
    assert not _banner("invoice-hub", demo=True).get("html")


def test_estimated_tax_is_the_texas_saas_rate_from_the_tax_calculator():
    """$100 of SaaS at 8.25% combined on the 80% taxable share is $6.60 (6.60%), not 8.25%, and says "estimate"."""
    from decimal import Decimal
    from apps import sales_page
    assert sales_page.TAX_RATE == Decimal("0.066")
    professional = next(t for t in sales_page.TIERS if t.id == "professional")
    base, tax, total = sales_page.totals(professional, annual=False)
    assert (base, tax, total) == (10000, 660, 10660)
    summary = sales_page.order_summary(professional, annual=False)
    assert "Estimated Texas sales tax on SaaS (6.60%)" in summary and "Estimated total" in summary


def test_roi_is_integer_cents_and_never_negative_hours():
    from apps import landing_data as data
    r = data.roi(80, 4, 40, 100)           # 76 saved hours at $40 against a $100 plan
    assert r == {"saved_hours": 76.0, "value_cents": 304000, "plan_cents": 10000, "net_cents": 294000,
                 "break_even_hours": 2.5}
    assert data.roi(2, 10, 40, 20)["saved_hours"] == 0.0 and data.roi(2, 10, 40, 20)["net_cents"] == -2000


def test_the_landing_page_shows_the_value_sections():
    at = _run()
    html = " ".join(e.proto.body for e in at.get("html"))
    assert "Why teams switch" in html and "Why not what you use today?" in html
    assert "10 days to under an hour" in html and "manufacturers and distributors" in html
    assert any(n.label == "Hours a month on matching and cleanup today" for n in at.number_input)


def test_the_plan_table_states_every_limit_and_says_none_is_enforced_yet():
    from apps import sales_page
    table = sales_page.comparison_html()
    assert "To be confirmed" not in table
    for term in ("1 user", "Up to 5 users", "1 organization", "Multiple organizations", "up to 25,000 rows per file"):
        assert term in table
    assert "does not enforce them" in table


def test_the_business_case_uses_the_real_plan_prices_and_breaks_even_from_the_calculator():
    at = _run()
    html = " ".join(e.proto.body for e in at.get("html"))
    assert "The business case" in html and "Who buys it" in html and "What has to be true." in html
    assert "Starter pays for itself after 0.5 hours" in html and "Professional after 2.5" in html
    assert "$200 or $1,000 a year" in html


def test_reviews_and_feedback_is_a_home_view_not_a_page():
    from apps import feedback
    from shared.layout import build_navigation  # noqa: F401  (import check: the nav builds without a feedback page)
    at = AppTest.from_file(str(ROOT / "apps" / "landing.py"), default_timeout=90)
    at.session_state[feedback.VIEW_KEY] = feedback.FEEDBACK_VIEW
    at.run()
    assert not at.exception
    assert [b.label for b in at.button] == ["Back to Home"]        # the landing page itself is not drawn
    at.button[0].click().run()
    assert feedback.VIEW_KEY not in at.session_state
    assert any(b.key == "pp-l-open-feedback" for b in at.button)    # the footer link's hidden trigger is back
