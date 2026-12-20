"""Offline regression tests for CTA selection (no network).

Case: Norm Reeves, Dec 19, 2026 live run. The vehicle page carried two
distinct "Contact Us" controls sharing one label (header nav + pricing
rail, modeled in contact.html). The tool tried one and excluded the
second because exclusion was keyed by label text. Exclusion is now by
element identity (cta_key), so the second control stays reachable.

Run:  python -m pytest tests/test_contact.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dealer_lead import cta_key, select_cta  # noqa: E402

VDP = "https://www.exampledealer.com/inventory/new-2026-hyundai-elantra/"


def candidate(index, text, in_nav=False):
    return {"index": index, "text": text, "inNav": in_nav,
            "key": cta_key(VDP, index)}


# Mirrors tests/contact.html: nav "Contact Us" (index 1), pricing-rail
# "Contact Us" (index 2), newsletter "Subscribe" (index 3).
CANDIDATES = [
    candidate(0, "New Vehicles", in_nav=True),
    candidate(1, "Contact Us", in_nav=True),
    candidate(2, "Contact Us"),
    candidate(3, "Subscribe"),
]


def test_fixture_has_two_contact_us_controls():
    html = (Path(__file__).parent / "contact.html").read_text()
    assert html.count(">Contact Us<") == 2


def test_pricing_rail_contact_us_beats_nav_contact_us():
    best = select_cta(CANDIDATES)
    assert best is not None
    assert best["key"] == cta_key(VDP, 2)


def test_excluding_one_contact_us_keeps_the_other_reachable():
    # Regression: label-keyed exclusion returned None here (both
    # controls share the label "contact us"); identity-keyed exclusion
    # must surface the second control.
    first = select_cta(CANDIDATES)
    second = select_cta(CANDIDATES, exclude={first["key"]})
    assert second is not None
    assert second["text"] == "Contact Us"
    assert second["key"] != first["key"]


def test_newsletter_subscribe_is_never_a_cta():
    best = select_cta([candidate(3, "Subscribe")])
    assert best is None


def test_excluding_every_contact_us_leaves_nothing():
    keys = {cta_key(VDP, 1), cta_key(VDP, 2)}
    assert select_cta(CANDIDATES, exclude=keys) is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"PASS {name}")
    print("All CTA selection tests passed.")
