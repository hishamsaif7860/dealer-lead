"""Offline regression tests for the Dec 20, 2026 improvement-run fixes.

Cases:
1. Galpin Ford — the inquiry modal visibly opened (Full Name / Email /
   Phone Number / comments) but was not a <form>, so form-only
   detection missed it. form_inventory now emits div-based
   pseudo-forms, and fill/submit address them by stamped attributes.
2. Winter Haven Honda — a telemarketing consent checkbox was
   auto-checked. Marketing consent is never auto-checked now.
3. Confirmation detection — a thank-you style redirect URL alone
   could confirm. URL is corroboration only; CONFIRMED requires
   explicit success wording.

Run:  python -m pytest tests/test_detection.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dealer_lead import (  # noqa: E402
    RunReport,
    check_confirmation,
    fill_lead_form,
    find_lead_form,
    is_marketing_consent,
    lead_form_score,
    new_context,
    no_text_confirmation_outcome,
    open_lead_form,
    launch_browser,
    submit_form,
    url_suggests_confirmation,
)

MODAL_HTML = (Path(__file__).parent / "modal.html").resolve()


def field(name, type_="text", label="", visible=True, required=False,
          tag="input", placeholder=""):
    return {"tag": tag, "type": type_, "name": name, "id": "",
            "placeholder": placeholder, "autocomplete": "",
            "required": required, "visible": visible, "label": label}


# --- 1. Pseudo-form scoring (Galpin-shaped) -------------------------------

GALPIN_LIKE = {
    "index": -1, "key": "p0", "pseudo": True, "id": "", "cls": "lead-modal",
    "action": "", "visible": True,
    "text": "Check Availability A representative from our team will "
            "confirm availability. Full Name Email Phone Number Comments",
    "fields": [
        field("fullname", label="Full Name", required=True),
        field("email", "email", "Email", required=True),
        field("phone", "tel", "Phone Number", required=True),
        field("comments", tag="textarea", label="Comments"),
    ],
}


def test_galpin_shaped_pseudo_form_scores_as_lead_form():
    assert lead_form_score(GALPIN_LIKE) >= 50


def test_search_only_pseudo_form_does_not_score():
    search = dict(GALPIN_LIKE, text="Search Inventory",
                  fields=[field("q", "search", placeholder="Search")])
    assert lead_form_score(search) < 50


# --- 2. Marketing-consent guard -------------------------------------------

def test_telemarketing_consent_is_marketing():
    f = field("telemarketing", "checkbox",
              "I consent to receive telemarketing calls and text "
              "messages.", required=True)
    assert is_marketing_consent(f)


def test_privacy_acknowledgment_is_not_marketing():
    f = field("privacy", "checkbox", "I agree to the privacy policy.",
              required=True)
    assert not is_marketing_consent(f)


# --- 3. URL alone never confirms ------------------------------------------

def test_url_hint_detects_thank_you_redirect():
    assert url_suggests_confirmation(
        "https://dealer.example/thank-you", "https://dealer.example/vdp")
    assert not url_suggests_confirmation(
        "https://dealer.example/vdp/2", "https://dealer.example/vdp")


def test_no_text_outcome_is_never_confirmed():
    for url_hint in (True, False):
        for form_gone in (True, False):
            outcome, _ = no_text_confirmation_outcome(
                url_hint=url_hint, url="https://dealer.example/thank-you",
                form_gone=form_gone, url_changed=True)
            assert outcome == "SUBMITTED_UNCONFIRMED"


def test_url_only_evidence_says_so():
    _, evidence = no_text_confirmation_outcome(
        url_hint=True, url="https://dealer.example/thank-you",
        form_gone=True, url_changed=True)
    assert "URL alone is not counted" in evidence


# --- End-to-end on the div-modal fixture (local file, no network) ---------

def test_div_modal_end_to_end():
    from playwright.sync_api import sync_playwright

    report = RunReport(homepage=MODAL_HTML.as_uri())
    with sync_playwright() as pw:
        browser = launch_browser(pw, headed=False, executable_path=None)
        try:
            context = new_context(browser)
            page = context.new_page()
            page.goto(MODAL_HTML.as_uri())

            found = open_lead_form(page, report)
            assert found is not None, "div modal not detected"
            frame, form = found
            assert form["pseudo"] is True

            problems = fill_lead_form(frame, form, "92392", report)
            assert "no email field was filled" not in problems
            assert "no phone field was filled" not in problems
            assert "marketing-consent checkbox left unchecked" in problems

            checked = frame.evaluate(
                """() => ({
                  telemarketing: document.querySelector(
                    '[name="telemarketing"]').checked,
                  privacy: document.querySelector(
                    '[name="privacy"]').checked,
                  email: document.querySelector(
                    '[name="email"]').value,
                })""")
            assert checked["telemarketing"] is False
            assert checked["privacy"] is True
            assert checked["email"] == "test@gmail.com"

            before_url = page.url
            assert submit_form(page, frame, form, report)
            outcome, evidence = check_confirmation(
                page, before_url, wait_seconds=10)
            assert outcome == "CONFIRMED"
            assert "Thank you for submitting" in evidence
        finally:
            browser.close()
