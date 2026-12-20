"""Offline unit tests for the heuristic scoring/classification logic.

These use URL and field patterns taken from the major dealer website
platforms (Dealer.com, DealerOn, Dealer Inspire, CDK/Sincro). They do not
touch the network. Run:  python -m pytest tests/  (or plain python).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dealer_lead import (  # noqa: E402
    SUCCESS_PATTERNS,
    field_kind,
    lead_form_score,
    score_inventory_link,
    score_vehicle_link,
    success_patterns_present,
)

ORIGIN = "https://www.exampledealer.com"


def link(href, text=""):
    return {"href": href, "text": text, "cls": ""}


def test_inventory_links_rank_new_above_used_and_service():
    candidates = [
        link(f"{ORIGIN}/used-inventory/index.htm", "Used Inventory"),
        link(f"{ORIGIN}/service/index.htm", "Service"),
        link(f"{ORIGIN}/new-inventory/index.htm", "New Inventory"),
        link(f"{ORIGIN}/new-vehicles/", "New Vehicles"),
        link(f"{ORIGIN}/finance/index.htm", "Finance"),
    ]
    scored = sorted(candidates,
                    key=lambda l: score_inventory_link(l, ORIGIN),
                    reverse=True)
    assert scored[0]["href"] in (
        f"{ORIGIN}/new-inventory/index.htm",
        f"{ORIGIN}/new-vehicles/",
    )
    assert score_inventory_link(candidates[0], ORIGIN) < 0
    assert score_inventory_link(candidates[1], ORIGIN) < 0


def test_inventory_link_offsite_rejected():
    offsite = link("https://www.cars.com/dealers/example", "New Inventory")
    assert score_inventory_link(offsite, ORIGIN) < 0


def test_vehicle_links_platform_patterns():
    vdp_links = [
        # Dealer.com
        f"{ORIGIN}/new/Ford/2026-Ford-F-150-abc123.htm",
        # Dealer Inspire
        f"{ORIGIN}/inventory/new-2026-chevrolet-silverado-1500-lt-"
        "1gcukde81tz567156/",
        # DealerOn
        f"{ORIGIN}/inventory/new-2026-toyota-camry-se-4t1daack1su123456/",
        # Sincro/CDK
        f"{ORIGIN}/VehicleDetails/new-2026-Honda-Accord-1HGCV1F30TA123456",
    ]
    for href in vdp_links:
        assert score_vehicle_link(link(href, "2026 Model")) >= 40, href


def test_vehicle_link_rejects_used_and_category():
    assert score_vehicle_link(
        link(f"{ORIGIN}/used/Ford/2021-Ford-F-150-xyz.htm")) < 0
    assert score_vehicle_link(
        link(f"{ORIGIN}/new-inventory/index.htm", "New Inventory")) < 40
    assert score_vehicle_link(
        link(f"{ORIGIN}/new-vehicles/ford/f-150/", "F-150")) < 40


def field(name="", id="", type="text", label="", placeholder="",
          tag="input", required=False, autocomplete=""):
    return {"name": name, "id": id, "type": type, "label": label,
            "placeholder": placeholder, "tag": tag,
            "required": required, "autocomplete": autocomplete,
            "visible": True}


def test_field_classification():
    assert field_kind(field(name="firstName")) == "first_name"
    assert field_kind(field(id="lead-first-name")) == "first_name"
    assert field_kind(field(name="last_name")) == "last_name"
    assert field_kind(field(type="email", name="contact")) == "email"
    assert field_kind(field(name="emailAddress")) == "email"
    assert field_kind(field(type="tel")) == "phone"
    assert field_kind(field(name="phoneNumber")) == "phone"
    assert field_kind(field(name="zipCode")) == "zip"
    assert field_kind(field(label="Postal Code")) == "zip"
    assert field_kind(field(name="fullName")) == "full_name"
    assert field_kind(field(tag="textarea", name="comments")) == "comments"
    assert field_kind(field(type="hidden", name="vin")) is None
    assert field_kind(field(type="submit")) is None


def test_lead_form_scoring():
    lead = {
        "index": 0, "id": "", "cls": "lead-form", "action": "/lead",
        "visible": True, "text": "Check Availability",
        "fields": [field(name="firstName"), field(name="lastName"),
                   field(type="email"), field(type="tel")],
    }
    search = {
        "index": 1, "id": "", "cls": "search", "action": "/search",
        "visible": True, "text": "Search inventory",
        "fields": [field(name="q", placeholder="Search")],
    }
    newsletter = {
        "index": 2, "id": "", "cls": "", "action": "/subscribe",
        "visible": True, "text": "Subscribe to our newsletter",
        "fields": [field(type="email")],
    }
    assert lead_form_score(lead) >= 50
    assert lead_form_score(search) < 50
    assert lead_form_score(newsletter) < 50


def test_success_baseline_ignores_preexisting_form_copy():
    # Generic contact-form instructions visible before submit match a
    # success pattern; the baseline guard must treat that as pre-existing
    # copy, not confirmation evidence (Bill Smith false positive, Dec 19).
    form_copy = ("Fill out the form below and a member of our team will "
                 "contact you with pricing.")
    baseline = success_patterns_present(form_copy)
    assert baseline  # the generic wording does match a pattern
    # The same wording after submit adds no new pattern.
    assert success_patterns_present(form_copy) - baseline == set()
    # A genuine thank-you after submit is a new pattern, not baseline.
    after = form_copy + " Thank you! We received your request."
    new_patterns = success_patterns_present(after) - baseline
    assert new_patterns
    assert any("thank" in SUCCESS_PATTERNS[i] for i in new_patterns)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"PASS {name}")
    print("All offline heuristic tests passed.")
