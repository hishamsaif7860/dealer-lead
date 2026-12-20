#!/usr/bin/env python3
"""
dealer_lead.py — submit a test inquiry on a dealership website, end to end.

Given only a dealership homepage URL, this tool:
  1. opens the homepage,
  2. finds and opens the new-vehicle inventory page,
  3. picks a vehicle and opens its details page (VDP),
  4. finds the lead/inquiry form on that page, fills it with the test
     details below, submits it, and
  5. reports whether the site confirmed receipt.

Nothing about any specific dealership is hard-coded: every step is driven by
generic heuristics (link text / URL patterns, form-field semantics) that work
across the common dealer website platforms (Dealer.com, DealerOn,
Dealer Inspire, CDK/Sincro, DealerFire, ...). The tool is a deterministic
script — there are zero LLM calls at runtime.

Outcomes:
  CONFIRMED              the site showed an explicit success message or a
                         thank-you page after submit.
  SUBMITTED_UNCONFIRMED  the form was submitted but the site gave no
                         explicit confirmation we could observe.
  BLOCKED                something stopped the run before a confirmed
                         submit (bot wall, CAPTCHA, no form found, ...).
                         The reason is always reported.

Exit codes: 0 = CONFIRMED, 2 = SUBMITTED_UNCONFIRMED, 3 = BLOCKED, 1 = error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Frame,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

# --------------------------------------------------------------------------
# Test-lead details (exactly as specified in the assessment brief).
# The ZIP is filled with the dealership's own ZIP, extracted from the site.
# --------------------------------------------------------------------------
LEAD = {
    "first_name": "Test",
    "last_name": "Lead",
    "full_name": "Test Lead",
    "phone": "847-654-3210",
    "email": "test@gmail.com",
    # Only used if a comments field is mandatory; otherwise left blank.
    "comments": "This is a test inquiry. Please disregard.",
}

USER_AGENT_OS = {
    "darwin": "Macintosh; Intel Mac OS X 10_15_7",
    "win32": "Windows NT 10.0; Win64; x64",
}.get(sys.platform, "X11; Linux x86_64")

# Generic inventory path patterns used only as a fallback when no usable
# inventory link can be found on the homepage. These are platform-level URL
# conventions, derived from the homepage origin — not dealer-specific URLs.
INVENTORY_PATH_GUESSES = [
    "/new-inventory/index.htm",   # Dealer.com
    "/new-vehicles/",             # DealerOn / Dealer Inspire
    "/new-inventory/",
    "/inventory/new/",
    "/searchnew.aspx",            # CDK
    "/VehicleSearchResults?search=new",  # Sincro/CDK
    "/new-cars/",
    "/inventory/?type=new",
    "/new/",
]

BOT_WALL_PATTERNS = [
    r"verify (that )?you are (a )?human",
    r"are you a robot",
    r"pardon our interruption",
    r"access (to this page )?(has been )?denied",
    r"checking your browser",
    r"press (and|&) hold",
    r"unusual traffic",
    r"bot detection",
    r"request blocked",
    r"security check",
]

SUCCESS_PATTERNS = [
    r"thank you",
    r"thanks for (your|contacting|reaching)",
    r"we('ve| have) received",
    r"received your (request|inquiry|message|information)",
    r"request (has been|was) (submitted|sent|received)",
    r"successfully submitted",
    r"submission (received|successful|complete)",
    r"we('ll| will) be in touch",
    r"we('ll| will) contact you",
    r"a member of our team will",
    r"confirmation (number|code|#)",
    r"your (inquiry|request|message) (has been|was)",
]

# Words that mark a link/button as NOT the thing we want.
NEGATIVE_LINK_WORDS = [
    "used", "pre-owned", "preowned", "certified", "service", "parts",
    "finance", "financing", "credit", "trade", "value your", "about",
    "contact", "directions", "hours", "staff", "careers", "blog",
    "specials", "offers", "lease deals", "rent", "fleet", "commercial",
    "collision", "body shop", "tires", "accessories", "recall",
]


@dataclass
class RunReport:
    homepage: str
    started_at: str = ""
    finished_at: str = ""
    platform_hint: str = "unknown"
    dealer_zip: str | None = None
    dealer_city: str | None = None
    dealer_state: str | None = None
    inventory_url: str | None = None
    vehicle_url: str | None = None
    vehicle_title: str | None = None
    vehicle_vin: str | None = None
    form_description: str | None = None
    outcome: str = "BLOCKED"
    reason: str = ""
    evidence: str = ""
    final_url: str | None = None
    screenshot: str | None = None
    steps: list[str] = field(default_factory=list)
    # Optional live-progress hook (used by web_app.py to stream steps).
    on_step: object = field(default=None, repr=False, compare=False)

    def log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {message}"
        self.steps.append(line)
        print(f"  {message}", flush=True)
        if callable(self.on_step):
            try:
                self.on_step(line)
            except Exception:
                pass


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "site"


def visible_text(page_or_frame) -> str:
    try:
        return page_or_frame.evaluate(
            "() => (document.body ? document.body.innerText : '')"
        ) or ""
    except Exception:
        return ""


def wait_settled(page: Page, timeout_ms: int = 8000) -> None:
    """Best-effort wait for the page to stop loading; never raises."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except Exception:
        pass
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass
    page.wait_for_timeout(600)


LAST_GOTO_ERROR = ""
LAST_GOTO_STATUS = 0


def goto(page: Page, url: str, timeout_ms: int = 45000) -> bool:
    global LAST_GOTO_ERROR, LAST_GOTO_STATUS
    LAST_GOTO_ERROR = ""
    LAST_GOTO_STATUS = 0
    try:
        response = page.goto(url, wait_until="domcontentloaded",
                             timeout=timeout_ms)
        if response is not None:
            LAST_GOTO_STATUS = response.status
    except PlaywrightTimeoutError:
        # A slow page may still have rendered enough to work with.
        if not page.url or page.url == "about:blank":
            LAST_GOTO_ERROR = f"timeout after {timeout_ms} ms"
            return False
    except Exception as exc:
        # Keep the concrete network error (DNS, TLS, tunnel, reset…) so a
        # BLOCKED report says *why* instead of just "did not load".
        LAST_GOTO_ERROR = str(exc).splitlines()[0][:200]
        return False
    wait_settled(page)
    return True


def detect_bot_wall(page: Page) -> str | None:
    """Return a short reason if the page looks like a bot wall, else None."""
    title = ""
    try:
        title = page.title()
    except Exception:
        pass
    text = (title + "\n" + visible_text(page)[:4000]).lower()
    for pattern in BOT_WALL_PATTERNS:
        if re.search(pattern, text):
            return f"bot-wall text matched /{pattern}/"
    # Cloudflare / DataDome / PerimeterX challenge containers.
    try:
        html = page.content().lower()
    except Exception:
        html = ""
    for marker, name in [
        ("challenges.cloudflare.com", "Cloudflare challenge"),
        ("captcha-delivery.com", "DataDome challenge"),
        ("px-captcha", "PerimeterX challenge"),
        ("geo.captcha-delivery", "DataDome challenge"),
    ]:
        if marker in html and len(visible_text(page)) < 1500:
            return name
    return None


def detect_platform(page: Page) -> str:
    """Best-effort identification of the dealer website platform."""
    try:
        html = page.content().lower()
    except Exception:
        return "unknown"
    signatures = [
        ("dealer.com", "Dealer.com (Cox Automotive)"),
        ("dealeron", "DealerOn"),
        ("dealerinspire", "Dealer Inspire"),
        ("dealer-inspire", "Dealer Inspire"),
        ("sincro", "Sincro/CDK"),
        ("cdkglobal", "CDK"),
        ("dealerfire", "DealerFire"),
        ("fusionzone", "FusionZone"),
        ("dealersocket", "DealerSocket"),
        ("reynolds", "Reynolds & Reynolds"),
        ("foxdealer", "Fox Dealer"),
        ("d2cmedia", "D2C Media"),
        ("360agency", "360.Agency"),
        ("cargurus", "CarGurus"),
        ("autotrader", "AutoTrader"),
        ("kbb.com", "KBB"),
    ]
    for marker, name in signatures:
        if marker in html:
            return name
    return "unknown"


def extract_dealer_zip(page: Page) -> str | None:
    """Find the dealership's own ZIP from JSON-LD or page text."""
    try:
        zips = page.evaluate(
            """() => {
              const out = [];
              document.querySelectorAll('script[type="application/ld+json"]')
                .forEach(s => {
                  const m = s.textContent.match(/"postalCode"\\s*:\\s*"?(\\d{5})/g);
                  if (m) m.forEach(x => out.push(x.match(/(\\d{5})/)[1]));
                });
              return out;
            }"""
        )
        if zips:
            return zips[0]
    except Exception:
        pass
    text = visible_text(page)
    # "City, ST 12345" style address in header/footer.
    m = re.search(r"\b[A-Z]{2}\s+(\d{5})(?:-\d{4})?\b", text)
    if m:
        return m.group(1)
    return None


def extract_dealer_location(page: Page) -> tuple[str | None, str | None]:
    """Dealer city/state from JSON-LD or a 'City, ST ZIP' footer line.

    Used only when a lead form *requires* city/state: the test lead then
    carries the dealership's own city/state, mirroring the brief's rule
    for the ZIP field.
    """
    try:
        loc = page.evaluate(
            """() => {
              let city = null, state = null;
              document.querySelectorAll('script[type="application/ld+json"]')
                .forEach(s => {
                  const c = s.textContent.match(
                    /"addressLocality"\\s*:\\s*"([^"]+)"/);
                  const r = s.textContent.match(
                    /"addressRegion"\\s*:\\s*"([^"]+)"/);
                  if (c && !city) city = c[1];
                  if (r && !state) state = r[1];
                });
              return [city, state];
            }"""
        )
        if loc and (loc[0] or loc[1]):
            return loc[0], loc[1]
    except Exception:
        pass
    text = visible_text(page)
    m = re.search(r"([A-Z][A-Za-z.'-]*(?: [A-Z][A-Za-z.'-]*)*),\s*"
                  r"([A-Z]{2})\s+\d{5}\b", text)
    if m:
        return m.group(1), m.group(2)
    return None, None


# --------------------------------------------------------------------------
# Overlay / popup handling
# --------------------------------------------------------------------------

DISMISS_TEXTS = [
    "accept all", "accept cookies", "accept", "i accept", "agree",
    "i agree", "got it", "ok", "okay", "allow all", "allow",
    "continue", "no thanks", "not now", "maybe later", "dismiss",
    "close", "×", "✕",
]


def dismiss_overlays(page: Page, report: RunReport) -> None:
    """
    Close cookie banners, promo modals and chat popups that intercept clicks.

    Deliberately conservative: only elements whose own text is a generic
    dismiss/accept label, or close buttons inside containers that look like
    cookie/consent/promo/newsletter overlays. Never touches lead forms.
    """
    try:
        clicked = page.evaluate(
            """(texts) => {
              const out = [];
              const isVisible = el => {
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 &&
                       s.visibility !== 'hidden' && s.display !== 'none';
              };
              const candidates = document.querySelectorAll(
                'button, a, [role="button"], input[type="button"]');
              for (const el of candidates) {
                if (!isVisible(el)) continue;
                const label = (el.innerText || el.value ||
                               el.getAttribute('aria-label') || '')
                              .trim().toLowerCase();
                if (!texts.includes(label)) continue;
                // Skip anything inside a form that has an email/phone field:
                // that is a lead form, not a banner.
                const form = el.closest('form');
                if (form && form.querySelector(
                      'input[type="email"], input[type="tel"]')) continue;
                // Prefer elements in overlay-ish containers, but a plain
                // "Accept"/"Got it" button anywhere is a banner 99% of
                // the time on dealer sites.
                const ctx = (el.className + ' ' + el.id + ' ' +
                  (el.closest('[class]')?.className || '')).toLowerCase();
                const overlayish = /cookie|consent|banner|popup|modal|promo|newsletter|gdpr|privacy|chat|offer/.test(ctx);
                if (overlayish || ['accept','accept all','accept cookies',
                    'i accept','got it','agree','i agree'].includes(label)) {
                  el.click();
                  out.push(label);
                }
              }
              return out;
            }""",
            DISMISS_TEXTS,
        )
        if clicked:
            report.log(f"Dismissed overlay(s): {', '.join(clicked[:4])}")
            page.wait_for_timeout(500)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Link discovery (inventory page, then vehicle page)
# --------------------------------------------------------------------------

def collect_links(page: Page) -> list[dict]:
    try:
        return page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]')).map(a => ({
                href: a.href,
                text: (a.innerText || a.getAttribute('aria-label') || '')
                        .trim().replace(/\\s+/g, ' ').slice(0, 160),
                cls: (a.className || '').toString().slice(0, 120),
            })).filter(l => l.href.startsWith('http'))"""
        )
    except Exception:
        return []


def score_inventory_link(link: dict, homepage_origin: str) -> int:
    href = link["href"].lower()
    text = link["text"].lower()
    if origin_of(link["href"]) != homepage_origin:
        return -100  # stay on the dealer's own site
    if any(w in text for w in NEGATIVE_LINK_WORDS):
        return -50
    score = 0
    # URL patterns, strongest first.
    for pattern, pts in [
        ("new-inventory", 60), ("new-vehicles", 60), ("inventory/new", 55),
        ("searchnew", 55), ("vehiclesearchresults", 40),
        ("new-cars", 45), ("/new/", 35), ("inventory", 25),
        ("cars-for-sale", 15), ("vehicles-for-sale", 15),
    ]:
        if pattern in href:
            score += pts
            break
    # Link-text patterns.
    for pattern, pts in [
        ("new inventory", 60), ("new vehicles", 55), ("shop new", 50),
        ("browse new", 50), ("view new", 45), ("new cars", 40),
        ("new trucks", 35), ("new suvs", 35), ("inventory", 20),
        ("shop all", 10),
    ]:
        if pattern in text:
            score += pts
            break
    if text == "new":
        score += 40
    # A bare model/category link ("/new/ford/f-150") is not the inventory
    # index; prefer shallow paths.
    path = urlparse(link["href"]).path.strip("/")
    depth = len([p for p in path.split("/") if p])
    if depth >= 3:
        score -= 15
    return score


def find_inventory_url(page: Page, report: RunReport) -> str | None:
    origin = origin_of(page.url)
    links = collect_links(page)
    scored = sorted(
        ((score_inventory_link(l, origin), l) for l in links),
        key=lambda t: t[0], reverse=True,
    )
    if scored and scored[0][0] >= 40:
        best = scored[0][1]
        report.log(
            f"Inventory link found on homepage: \"{best['text']}\" "
            f"-> {best['href']} (score {scored[0][0]})"
        )
        return best["href"]


def click_link_by_href(page: Page, href: str, report: RunReport) -> bool:
    """Click the on-page anchor for `href` instead of goto()-ing it.

    Clicking is the ordinary way a shopper reaches inventory: it carries
    the referer and session cookies naturally, where a bare goto to the
    same URL can look like a cold deep-link to bot management.
    Returns True if the click navigated somewhere new.
    """
    before = page.url
    try:
        page.wait_for_timeout(1200)  # human-scale pacing
        clicked = page.evaluate(
            """(target) => {
              const a = Array.from(document.querySelectorAll('a[href]'))
                .find(el => el.href === target);
              if (!a) return false;
              a.scrollIntoView({block: 'center'});
              a.click();
              return true;
            }""",
            href,
        )
        if not clicked:
            return False
        for _ in range(20):
            page.wait_for_timeout(500)
            if page.url != before:
                wait_settled(page)
                return True
        return False
    except Exception:
        return False
    report.log("No confident inventory link on homepage; "
               "trying generic platform URL patterns.")
    return None


def looks_like_inventory(page: Page) -> bool:
    """Heuristic: page lists multiple vehicles / has inventory filters."""
    text = visible_text(page).lower()
    if detect_bot_wall(page):
        return False
    vehicle_links = [l for l in collect_links(page)
                     if score_vehicle_link(l) >= 40]
    if len(vehicle_links) >= 3:
        return True
    signals = ["filter", "sort by", "vehicles found", "results",
               "msrp", "stock #", "vin"]
    return sum(s in text for s in signals) >= 3 and len(vehicle_links) >= 1


MAKES = [
    "ford", "chevrolet", "chevy", "gmc", "ram", "jeep", "dodge",
    "chrysler", "toyota", "honda", "nissan", "hyundai", "kia", "subaru",
    "mazda", "volkswagen", "bmw", "mercedes", "audi", "lexus", "acura",
    "infiniti", "cadillac", "buick", "lincoln", "volvo", "porsche",
    "land-rover", "jaguar", "mitsubishi", "tesla", "rivian", "genesis",
    "alfa-romeo", "fiat", "mini", "maserati", "bentley", "rolls-royce",
]


def score_vehicle_link(link: dict) -> int:
    href = link["href"].lower()
    text = link["text"].lower()
    path = urlparse(link["href"]).path.lower()
    if any(w in href for w in ["used", "pre-owned", "preowned",
                               "certified", "/service", "/parts",
                               "/finance", "/about", "/contact"]):
        return -50
    score = 0
    year_in_path = re.search(r"/(20[2-3]\d)[-/]", path)
    year_in_text = re.search(r"\b(20[2-3]\d)\b", text)
    make_in_path = any(m in path for m in MAKES)
    vin_in_path = re.search(r"[a-hj-npr-z0-9]{17}", path)
    if "/new/" in path and year_in_path:
        score += 55
    if "/inventory/new-" in path:
        score += 55
    if "/vehicledetails/" in path or "/vehicle/" in path or "/vdp" in path:
        score += 45
    if "/details/" in path and year_in_path:
        score += 45
    if vin_in_path:
        score += 30
    if year_in_path and make_in_path:
        score += 25
    if year_in_text and any(m.replace("-", " ") in text for m in MAKES):
        score += 20
    if "view details" in text or "view vehicle" in text:
        score += 15
    # Category / search pages are not VDPs.
    if any(w in path for w in ["inventory", "search", "results"]) and \
            not vin_in_path and not year_in_path:
        score -= 40
    return score


def find_vehicle_url(page: Page, report: RunReport) -> str | None:
    # Scroll to trigger lazy-loaded inventory cards.
    for _ in range(3):
        try:
            page.mouse.wheel(0, 2500)
        except Exception:
            break
        page.wait_for_timeout(700)
    links = collect_links(page)
    origin = origin_of(page.url)
    scored = sorted(
        ((score_vehicle_link(l), l) for l in links
         if origin_of(l["href"]) == origin),
        key=lambda t: t[0], reverse=True,
    )
    # Dedupe by href, keep best score per URL.
    seen: dict[str, tuple[int, dict]] = {}
    for score, link in scored:
        if link["href"] not in seen:
            seen[link["href"]] = (score, link)
    ranked = sorted(seen.values(), key=lambda t: t[0], reverse=True)
    if ranked and ranked[0][0] >= 40:
        score, best = ranked[0]
        report.log(
            f"Vehicle link found: \"{best['text'][:80]}\" "
            f"-> {best['href']} (score {score})"
        )
        return best["href"]
    return None


# --------------------------------------------------------------------------
# Lead-form discovery and filling
# --------------------------------------------------------------------------

# CTA texts that usually open a lead form on a VDP, best first.
CTA_PATTERNS = [
    (r"check availability", 90),
    (r"get (e-?price|today'?s price|best price|internet price|quote)", 85),
    (r"unlock (e-?price|price|savings)", 85),
    (r"request (info|information|a quote|pricing)", 80),
    (r"i'?m interested", 75),
    (r"ask (a question|about this)", 70),
    (r"contact (us|dealer|sales)", 65),
    (r"^contact$", 58),
    (r"more info|get more info", 60),
    (r"send (us )?a message|message us", 55),
    (r"schedule (a )?test drive", 60),
    (r"email (us|dealer)", 55),
    (r"get started", 40),
    (r"inquire|enquire", 70),
]

CTA_NEGATIVE = [
    "call", "text us", "chat", "directions", "value", "trade",
    "finance", "credit", "apply", "payment", "calculator", "service",
    "parts", "window sticker", "share", "print", "save", "compare",
    "brochure", "build", "reserve", "buy online", "start buying",
    "pre-qualify", "prequalify", "approval",
]


def frames_of(page: Page) -> list[Frame]:
    frames = [page.main_frame]
    for frame in page.frames:
        if frame is not page.main_frame:
            frames.append(frame)
    return frames


def form_inventory(frame: Frame) -> list[dict]:
    """Describe every form in a frame: does it look like a lead form?

    Covers real <form> elements and div-based lead modals (Galpin Ford,
    Dec 20, 2026: the inquiry modal visibly opened with Full Name /
    Email / Phone / comments fields, but it was not a <form>, so a
    form-only inventory missed it). Visible fields outside any <form>
    are grouped by their modal/dialog container into pseudo-forms.

    Every inventoried container and field is stamped with data-dl-*
    attributes so fill/submit can address it stably, pseudo or not.
    """
    try:
        return frame.evaluate(
            """() => {
              const describe = el => ({
                tag: el.tagName.toLowerCase(),
                type: (el.getAttribute('type') || '').toLowerCase(),
                name: el.getAttribute('name') || '',
                id: el.id || '',
                placeholder: el.getAttribute('placeholder') || '',
                autocomplete: el.getAttribute('autocomplete') || '',
                required: !!el.required ||
                          el.getAttribute('aria-required') === 'true',
                visible: !!(el.offsetWidth || el.offsetHeight),
                label: (() => {
                  if (el.id) {
                    const l = document.querySelector(
                      'label[for="' + CSS.escape(el.id) + '"]');
                    if (l) return l.innerText.trim();
                  }
                  const wrap = el.closest('label');
                  if (wrap) return wrap.innerText.trim();
                  return el.getAttribute('aria-label') || '';
                })(),
              });
              const stamp = (container, key, fieldEls) => {
                container.setAttribute('data-dl-form', key);
                fieldEls.forEach((el, j) =>
                  el.setAttribute('data-dl-field', key + ':' + j));
              };
              const out = [];
              Array.from(document.querySelectorAll('form'))
                .forEach((f, i) => {
                  const fieldEls = Array.from(f.querySelectorAll(
                    'input, select, textarea'));
                  const key = 'f' + i;
                  stamp(f, key, fieldEls);
                  const r = f.getBoundingClientRect();
                  out.push({
                    index: i, key, pseudo: false,
                    id: f.id || '',
                    cls: (f.className || '').toString().slice(0, 120),
                    action: f.getAttribute('action') || '',
                    visible: r.width > 0 && r.height > 0,
                    fields: fieldEls.map(describe),
                    text: (f.innerText || '').slice(0, 300),
                  });
                });
              // Pseudo-forms: visible fields with no <form> ancestor,
              // grouped by modal/dialog/lead container.
              const CONTAINER_SEL =
                '[role="dialog"], dialog, [class*="modal" i], ' +
                '[class*="lead-form" i], [class*="leadform" i], ' +
                '[class*="inquiry" i], [class*="contact-form" i], ' +
                '[class*="get-price" i], [class*="eprice" i]';
              const orphans = Array.from(document.querySelectorAll(
                'input, select, textarea')).filter(el =>
                  !el.closest('form') &&
                  (el.offsetWidth || el.offsetHeight) &&
                  !['hidden', 'submit', 'button', 'image', 'file']
                    .includes((el.getAttribute('type') || '')
                      .toLowerCase()));
              const groups = new Map();
              for (const el of orphans) {
                const c = el.closest(CONTAINER_SEL) || document.body;
                if (!groups.has(c)) groups.set(c, []);
                groups.get(c).push(el);
              }
              let p = 0;
              for (const [container, fieldEls] of groups) {
                if (fieldEls.length < 2) continue;
                const key = 'p' + (p++);
                stamp(container, key, fieldEls);
                const r = container.getBoundingClientRect();
                out.push({
                  index: -1, key, pseudo: true,
                  id: container.id || '',
                  cls: (container.className || '').toString()
                    .slice(0, 120),
                  action: '',
                  visible: (r.width > 0 && r.height > 0) ||
                    fieldEls.some(el => el.offsetWidth ||
                                         el.offsetHeight),
                  fields: fieldEls.map(describe),
                  text: (container.innerText || '').slice(0, 300),
                });
              }
              return out;
            }"""
        )
    except Exception:
        return []


def field_kind(field_info: dict) -> str | None:
    """Classify a form field from its type/name/id/label/placeholder."""
    hay = " ".join([
        field_info.get("name", ""), field_info.get("id", ""),
        field_info.get("placeholder", ""), field_info.get("label", ""),
        field_info.get("autocomplete", ""),
    ]).lower()
    ftype = field_info.get("type", "")
    if ftype in ("hidden", "submit", "button", "image", "file"):
        return None
    if ftype == "email" or "email" in hay or "e-mail" in hay:
        return "email"
    if ftype == "tel" or re.search(r"phone|mobile|cell|telephone", hay):
        return "phone"
    if re.search(r"first.?name|given.?name|(?<![a-z])fname", hay):
        return "first_name"
    # Check full-name before last-name: "fullname" contains "lname".
    if re.search(r"full.?name|your.?name", hay):
        return "full_name"
    if re.search(r"last.?name|family.?name|(?<![a-z])lname|surname", hay):
        return "last_name"
    if re.search(r"zip|postal", hay):
        return "zip"
    if ftype in ("checkbox", "radio"):
        return ftype
    if field_info.get("tag") == "select":
        return "select"
    if field_info.get("tag") == "textarea" or \
            re.search(r"comment|message|question|note", hay):
        return "comments"
    if re.search(r"\bname\b|full.?name|your.?name", hay):
        return "full_name"
    if re.search(r"city", hay):
        return "city"
    if re.search(r"state", hay):
        return "state"
    if re.search(r"address|street", hay):
        return "address"
    return "other"


def lead_form_score(form: dict) -> int:
    kinds = [field_kind(f) for f in form["fields"]]
    score = 0
    if "email" in kinds:
        score += 40
    if "phone" in kinds:
        score += 30
    if "first_name" in kinds or "full_name" in kinds:
        score += 20
    if "last_name" in kinds:
        score += 10
    text = (form["text"] + " " + form["cls"] + " " + form["id"]).lower()
    if any(w in text for w in ["availability", "eprice", "e-price",
                               "test drive", "inquiry", "contact",
                               "get price", "quote"]):
        score += 15
    # Not a lead form: search boxes, newsletter-only, finance apps.
    if any(w in text for w in ["search", "newsletter", "subscribe",
                               "credit application", "finance application",
                               "service appointment", "schedule service",
                               "parts order", "login", "sign in"]):
        score -= 60
    # A form a human can actually see beats a hidden duplicate/template
    # form with identical fields (DealerOn VDPs carry both). Weight by
    # field visibility, not just the form's own box.
    visible_kinds = [field_kind(f) for f in form["fields"] if f["visible"]]
    if "email" in visible_kinds or "phone" in visible_kinds:
        score += 25
    if not form["visible"]:
        score -= 35
    return score


def find_lead_form(page: Page) -> tuple[Frame, dict] | None:
    """Best lead form across the page and all its iframes, if any."""
    best: tuple[int, Frame, dict] | None = None
    for frame in frames_of(page):
        for form in form_inventory(frame):
            score = lead_form_score(form)
            if best is None or score > best[0]:
                best = (score, frame, form)
    if best and best[0] >= 50:
        return best[1], best[2]
    return None


def cta_key(frame_url: str, index: int) -> str:
    """Identity of one CTA element: its frame URL plus its position in
    that frame's CTA selector order. Two controls can share a label
    ("Contact Us" in the nav and in the pricing rail); identity, not
    label, is what 'already tried' must track."""
    return f"{frame_url}#{index}"


def select_cta(candidates: list[dict],
               exclude: set[str] | None = None) -> dict | None:
    """Best CTA from gathered candidates, skipping excluded identities.

    Each candidate carries text, inNav, and key (see cta_key). Exclusion
    is by key: excluding one "Contact Us" control must not exclude a
    second, distinct control with the same label (Norm Reeves, Dec 19:
    the label-based exclusion skipped the pricing-rail control after
    the first "Contact Us" was tried).
    """
    best: tuple[int, dict] | None = None
    for el in candidates:
        if exclude and el.get("key") in exclude:
            continue
        text = el["text"].lower()
        if any(w in text for w in CTA_NEGATIVE):
            continue
        for pattern, pts in CTA_PATTERNS:
            if re.search(pattern, text):
                # Header/nav links ("Contact" in the menu) navigate
                # away from the vehicle; the same label in the
                # pricing rail opens the lead form. Penalize nav.
                if el.get("inNav"):
                    pts -= 45
                if best is None or pts > best[0]:
                    best = (pts, el)
                break
    return best[1] if best else None


def find_cta(page: Page,
             exclude: set[str] | None = None) -> tuple[Frame, dict] | None:
    """Best 'open the lead form' button/link on the page.

    `exclude` holds cta_key identities already tried, so successive
    calls walk down the CTA ranking instead of repeating the best
    match — without hiding a different control that shares its label.
    """
    candidates: list[dict] = []
    for frame in frames_of(page):
        try:
            elements = frame.evaluate(
                """() => Array.from(document.querySelectorAll(
                    'button, a, [role="button"], input[type="button"], ' +
                    'input[type="submit"]')).map((el, i) => {
                  const r = el.getBoundingClientRect();
                  return {
                    index: i,
                    tag: el.tagName.toLowerCase(),
                    text: (el.innerText || el.value ||
                           el.getAttribute('aria-label') || '')
                          .trim().replace(/\\s+/g, ' ').slice(0, 120),
                    href: el.href || '',
                    visible: r.width > 0 && r.height > 0,
                    inNav: !!el.closest('header, nav, [role="banner"], ' +
                                        '[role="navigation"]'),
                  };
                }).filter(e => e.visible && e.text)"""
            )
        except Exception:
            continue
        for el in elements:
            el["key"] = cta_key(frame.url, el["index"])
            el["_frame"] = frame
            candidates.append(el)
    best = select_cta(candidates, exclude)
    if best:
        frame = best.pop("_frame")
        return frame, best
    return None


def click_element(frame: Frame, index: int, selector: str) -> bool:
    """Click the index-th element matching selector; JS-click fallback."""
    try:
        locator = frame.locator(selector).nth(index)
        locator.scroll_into_view_if_needed(timeout=5000)
        locator.click(timeout=5000)
        return True
    except Exception:
        pass
    try:
        return bool(frame.evaluate(
            """([sel, idx]) => {
              const el = document.querySelectorAll(sel)[idx];
              if (!el) return false;
              el.scrollIntoView({block: 'center'});
              el.click();
              return true;
            }""",
            [selector, index],
        ))
    except Exception:
        return False


CTA_SELECTOR = ('button, a, [role="button"], input[type="button"], '
                'input[type="submit"]')


def scroll_page(page: Page) -> None:
    """Scroll down and back up so lazy-rendered sections materialize."""
    try:
        page.evaluate(
            """async () => {
              const h = document.body.scrollHeight;
              for (const y of [h * 0.35, h * 0.7, h, 0]) {
                window.scrollTo(0, y);
                await new Promise(r => setTimeout(r, 350));
              }
            }"""
        )
        page.wait_for_timeout(600)
    except Exception:
        pass


def open_lead_form(page: Page, report: RunReport) -> tuple[Frame, dict] | None:
    """
    Strategy ladder:
      1. a lead form already visible on the VDP;
      2. click the best CTA (Check Availability / Get ePrice / ...) and
         look again — modal, slide-in, iframe, or a navigation;
      3. try the next-best CTAs if the first one led nowhere.
    """
    # Some platforms only render the lead-form section once it scrolls
    # into view (IntersectionObserver-gated). Scroll first, then look.
    scroll_page(page)
    found = find_lead_form(page)
    if found and found[1]["visible"]:
        report.log("Lead form already present on the vehicle page.")
        return found

    tried_keys: set[str] = set()
    for attempt in range(3):
        cta = find_cta(page, exclude=tried_keys)
        if not cta:
            break
        frame, el = cta
        tried_keys.add(el["key"])
        report.log(f"Clicking CTA \"{el['text']}\" to open the lead form "
                   f"(attempt {attempt + 1}).")
        dismiss_overlays(page, report)
        before_url = page.url
        if not click_element(frame, el["index"], CTA_SELECTOR):
            report.log("CTA click failed; trying next strategy.")
            continue
        # Give a modal / iframe / navigation time to appear. DealerOn
        # lead modals can take several seconds to render their form.
        for poll in range(20):
            page.wait_for_timeout(750)
            if poll == 6:
                scroll_page(page)
            found = find_lead_form(page)
            if found and found[1]["visible"]:
                report.log("Lead form opened after CTA click.")
                return found
            if page.url != before_url:
                wait_settled(page)
                dismiss_overlays(page, report)
                found = find_lead_form(page)
                if found:
                    report.log("CTA navigated to a page with a lead form.")
                    return found
                # Wrong turn (e.g. a nav link): go back to the vehicle
                # page and try the next CTA instead of wandering.
                report.log("CTA led to a page without a lead form; "
                           "returning to the vehicle page.")
                try:
                    page.goto(before_url, timeout=45000,
                              wait_until="domcontentloaded")
                    wait_settled(page)
                    dismiss_overlays(page, report)
                except Exception:
                    pass
                break
    # Last resort: a form that exists but is not flagged visible
    # (some platforms keep it in a hidden container until JS shows it).
    # Scroll it into view first — scroll-gated rendering may reveal it —
    # then re-check before settling for the hidden copy.
    found = find_lead_form(page)
    if found:
        frame, form = found
        try:
            frame.evaluate(
                """([formKey, formIdx]) => {
                  let form = document.querySelector(
                    '[data-dl-form="' + formKey + '"]');
                  if (!form && formIdx >= 0)
                    form = document.querySelectorAll('form')[formIdx];
                  if (form) form.scrollIntoView({block: 'center'});
                }""",
                [form.get("key", ""), form["index"]],
            )
            page.wait_for_timeout(1500)
        except Exception:
            pass
        refreshed = find_lead_form(page)
        if refreshed and refreshed[1]["visible"]:
            report.log("Lead form became visible after scrolling to it.")
            return refreshed
        report.log("Using lead form found in page markup (not flagged "
                   "visible).")
        return found
    return None


def set_field_value(frame: Frame, form: dict, field_index: int,
                    value: str) -> bool:
    """Fill one inventoried field, with JS fallback.

    Fields are addressed by the data-dl-field stamp form_inventory
    applied, so div-based pseudo-forms fill exactly like real forms.
    """
    try:
        ok = frame.evaluate(
            """([formKey, formIdx, fieldIdx, value]) => {
              let el = document.querySelector(
                '[data-dl-field="' + formKey + ':' + fieldIdx + '"]');
              if (!el && formIdx >= 0) {
                const form = document.querySelectorAll('form')[formIdx];
                if (form) el = form.querySelectorAll(
                  'input, select, textarea')[fieldIdx];
              }
              if (!el) return false;
              el.scrollIntoView({block: 'center'});
              el.focus();
              const proto = el.tagName === 'TEXTAREA'
                ? HTMLTextAreaElement.prototype
                : el.tagName === 'SELECT'
                  ? HTMLSelectElement.prototype
                  : HTMLInputElement.prototype;
              const setter = Object.getOwnPropertyDescriptor(proto, 'value');
              if (setter && setter.set) setter.set.call(el, value);
              else el.value = value;
              el.dispatchEvent(new Event('input', {bubbles: true}));
              el.dispatchEvent(new Event('change', {bubbles: true}));
              el.dispatchEvent(new Event('blur', {bubbles: true}));
              return el.value === value ||
                     el.value.replace(/\\D/g, '') ===
                       value.replace(/\\D/g, '');
            }""",
            [form.get("key", ""), form["index"], field_index, value],
        )
        return bool(ok)
    except Exception:
        return False


MARKETING_CONSENT_RE = re.compile(
    r"telemarket|marketing|promotional|text message|\bsms\b|"
    r"newsletter|subscribe|special offers|phone calls|call me|"
    r"auto.?dial|prerecorded",
    re.I,
)


def is_marketing_consent(field_info: dict) -> bool:
    """True for checkboxes consenting to marketing contact.

    Winter Haven, Dec 20, 2026: the tool auto-checked a telemarketing
    consent box. A test inquiry must never opt the (fictitious) lead
    into marketing calls/texts; required privacy/terms acknowledgments
    are not marketing consent and stay checkable.
    """
    hay = " ".join([
        field_info.get("label", ""), field_info.get("name", ""),
        field_info.get("id", ""), field_info.get("placeholder", ""),
    ])
    return bool(MARKETING_CONSENT_RE.search(hay))


def fill_lead_form(frame: Frame, form: dict, dealer_zip: str | None,
                   report: RunReport,
                   dealer_city: str | None = None,
                   dealer_state: str | None = None) -> list[str]:
    """Fill the form with the test-lead details. Returns problems found."""
    problems: list[str] = []
    values = {
        "first_name": LEAD["first_name"],
        "last_name": LEAD["last_name"],
        "full_name": LEAD["full_name"],
        "phone": LEAD["phone"],
        "email": LEAD["email"],
        "zip": dealer_zip or "",
    }
    # City/state only when the form requires them (brief specifies
    # name/phone/email/ZIP; dealer city/state mirrors the ZIP rule).
    required_values = {
        "city": dealer_city or "",
        "state": dealer_state or "",
    }
    filled: list[str] = []
    for idx, field_info in enumerate(form["fields"]):
        kind = field_kind(field_info)
        if kind in values and values[kind]:
            if set_field_value(frame, form, idx, values[kind]):
                filled.append(kind)
            else:
                problems.append(f"could not fill {kind}")
        elif kind in required_values and field_info["required"] \
                and required_values[kind]:
            if set_field_value(frame, form, idx,
                               required_values[kind]):
                filled.append(kind)
            else:
                problems.append(f"could not fill required {kind}")
        elif kind == "zip" and field_info["required"] and not dealer_zip:
            problems.append("ZIP required but dealer ZIP not found on site")
        elif kind == "comments" and field_info["required"]:
            set_field_value(frame, form, idx, LEAD["comments"])
            filled.append("comments (required)")
        elif kind == "select" and field_info["required"]:
            # Pick a sensible option: Email for contact preference,
            # otherwise the first real (non-placeholder) option.
            try:
                chosen = frame.evaluate(
                    """([formKey, formIdx, fieldIdx, dealerState]) => {
                      let el = document.querySelector(
                        '[data-dl-field="' + formKey + ':' + fieldIdx +
                        '"]');
                      if (!el && formIdx >= 0) {
                        const form = document
                          .querySelectorAll('form')[formIdx];
                        if (form) el = form.querySelectorAll(
                          'input, select, textarea')[fieldIdx];
                      }
                      if (!el || el.tagName !== 'SELECT') return null;
                      const opts = Array.from(el.options);
                      // State dropdown: pick the dealer's own state.
                      let pick = null;
                      if (dealerState) {
                        pick = opts.find(o => o.value &&
                          (o.value.toUpperCase() ===
                             dealerState.toUpperCase() ||
                           o.text.trim().toUpperCase() ===
                             dealerState.toUpperCase()));
                      }
                      if (!pick) {
                        const email = opts.find(o =>
                          /email/i.test(o.text) && o.value);
                        pick = email || opts.find(o =>
                          o.value && !/select|choose|please/i.test(o.text));
                      }
                      if (!pick) return null;
                      el.value = pick.value;
                      el.dispatchEvent(new Event('change', {bubbles: true}));
                      return pick.text.trim();
                    }""",
                    [form.get("key", ""), form["index"], idx,
                     dealer_state or ""],
                )
                if chosen:
                    filled.append(f"select={chosen}")
            except Exception:
                pass
        elif kind == "checkbox" and is_marketing_consent(field_info):
            # Never opt a test lead into marketing calls/texts, even
            # when the box is marked required; if the form then refuses
            # to submit, that is an honest BLOCKED, not a consent.
            report.log("Skipped marketing-consent checkbox: "
                       f"\"{(field_info.get('label') or '')[:80]}\"")
            problems.append("marketing-consent checkbox left unchecked")
        elif kind == "checkbox" and field_info["required"]:
            try:
                frame.evaluate(
                    """([formKey, formIdx, fieldIdx]) => {
                      let el = document.querySelector(
                        '[data-dl-field="' + formKey + ':' + fieldIdx +
                        '"]');
                      if (!el && formIdx >= 0) {
                        const form = document
                          .querySelectorAll('form')[formIdx];
                        if (form) el = form.querySelectorAll(
                          'input, select, textarea')[fieldIdx];
                      }
                      if (el && !el.checked) el.click();
                    }""",
                    [form.get("key", ""), form["index"], idx],
                )
                filled.append("required checkbox")
            except Exception:
                pass
        elif kind == "radio":
            # Prefer "Email" as contact method when offered.
            label = (field_info.get("label") or "").lower()
            name = (field_info.get("name") or "").lower()
            if "email" in label and ("contact" in name or "prefer" in name
                                     or "method" in name):
                try:
                    frame.evaluate(
                        """([formKey, formIdx, fieldIdx]) => {
                          let el = document.querySelector(
                            '[data-dl-field="' + formKey + ':' +
                            fieldIdx + '"]');
                          if (!el && formIdx >= 0) {
                            const form = document
                              .querySelectorAll('form')[formIdx];
                            if (form) el = form.querySelectorAll(
                              'input, select, textarea')[fieldIdx];
                          }
                          if (el && !el.checked) el.click();
                        }""",
                        [form.get("key", ""), form["index"], idx],
                    )
                    filled.append("contact preference=email")
                except Exception:
                    pass
    report.log(f"Filled fields: {', '.join(filled) if filled else 'none'}")
    for required_kind in ("email", "phone"):
        if required_kind not in filled:
            problems.append(f"no {required_kind} field was filled")
    # Surface any other required field left empty: a silent validation
    # failure after submit looks exactly like "no confirmation", so the
    # report must name what was missing.
    filled_kinds = {k.split("=")[0].split(" ")[0] for k in filled}
    for field_info in form["fields"]:
        kind = field_kind(field_info)
        if field_info["required"] and kind and kind not in filled_kinds \
                and kind not in ("checkbox", "radio", "select"):
            problems.append(
                f"required {kind} field left empty "
                f"(name={field_info['name']!r})")
    return problems


def captcha_state(page: Page) -> str:
    """
    'none'    — no CAPTCHA on the page
    'invisible' — reCAPTCHA v3 / Turnstile invisible (submit may pass)
    'checkbox'  — an explicit "I'm not a robot" style challenge is shown
    """
    try:
        html = page.content().lower()
    except Exception:
        return "none"
    if "hcaptcha.com" in html or "h-captcha" in html:
        return "checkbox"
    if "challenges.cloudflare.com" in html and "turnstile" in html:
        return "invisible"
    if "recaptcha" in html:
        # v3/invisible has no visible checkbox iframe with a title.
        try:
            has_checkbox = page.evaluate(
                """() => Array.from(document.querySelectorAll('iframe'))
                  .some(f => /recaptcha/i.test(f.src) &&
                             f.offsetWidth > 50 && f.offsetHeight > 30 &&
                             /anchor/.test(f.src))"""
            )
        except Exception:
            has_checkbox = False
        return "checkbox" if has_checkbox else "invisible"
    return "none"


def try_captcha_checkbox(page: Page, report: RunReport) -> bool:
    """
    One normal click on a CAPTCHA checkbox, exactly as a human would.
    Returns True if a token was issued. If an image challenge appears we
    stop — solving those is out of scope and reported as BLOCKED.
    """
    for frame in frames_of(page):
        if "recaptcha" in frame.url and "anchor" in frame.url:
            try:
                frame.locator("#recaptcha-anchor").click(timeout=4000)
                report.log("Clicked reCAPTCHA checkbox once.")
                page.wait_for_timeout(3000)
                token = page.evaluate(
                    "() => { const t = document.querySelector("
                    "'textarea[name=\"g-recaptcha-response\"]'); "
                    "return t ? t.value.length : 0; }"
                )
                return bool(token)
            except Exception:
                return False
    return False


def submit_form(page: Page, frame: Frame, form: dict,
                report: RunReport) -> bool:
    """Click the form's submit control. Returns True if a click happened."""
    # Prefer a real submit button inside the form; fall back to a
    # button whose text sounds like submitting an inquiry.
    try:
        clicked = frame.evaluate(
            """([formKey, formIdx]) => {
              let form = document.querySelector(
                '[data-dl-form="' + formKey + '"]');
              if (!form && formIdx >= 0)
                form = document.querySelectorAll('form')[formIdx];
              if (!form) return null;
              const buttons = Array.from(form.querySelectorAll(
                'button, input[type="submit"], input[type="button"], ' +
                '[role="button"]'));
              const label = b => (b.innerText || b.value || '')
                                   .trim().toLowerCase();
              const isVisible = b => {
                const r = b.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              let target = buttons.find(b =>
                (b.type === 'submit') && isVisible(b) &&
                !/search|login|sign in/.test(label(b)));
              if (!target) {
                target = buttons.find(b => isVisible(b) &&
                  /submit|send|request|check availability|get (e-?price|quote|started)|contact|inquire|schedule/.test(label(b)));
              }
              if (!target) return null;
              target.scrollIntoView({block: 'center'});
              target.click();
              return label(target) || target.type;
            }""",
            [form.get("key", ""), form["index"]],
        )
    except Exception:
        clicked = None
    if clicked:
        report.log(f"Clicked submit control: \"{clicked}\"")
        return True
    # No visible submit button (hidden-container form). JS-click the
    # form's real submit button anyway: site lead pipelines bind to the
    # button's click handler, which requestSubmit() may not trigger.
    try:
        clicked = frame.evaluate(
            """([formKey, formIdx]) => {
              let form = document.querySelector(
                '[data-dl-form="' + formKey + '"]');
              if (!form && formIdx >= 0)
                form = document.querySelectorAll('form')[formIdx];
              if (!form) return null;
              const buttons = Array.from(form.querySelectorAll(
                'button, input[type="submit"], input[type="button"], ' +
                '[role="button"]'));
              const label = b => (b.innerText || b.value || '')
                                   .trim().toLowerCase();
              let target = buttons.find(b => b.type === 'submit' &&
                !/search|login|sign in/.test(label(b)));
              if (!target) {
                target = buttons.find(b =>
                  /submit|send|request|check availability|get (e-?price|quote|started)|contact|inquire|schedule/.test(label(b)));
              }
              if (!target) return null;
              target.click();
              return label(target) || target.type;
            }""",
            [form.get("key", ""), form["index"]],
        )
    except Exception:
        clicked = None
    if clicked:
        report.log(f"Clicked submit control (not flagged visible): "
                   f"\"{clicked}\"")
        return True
    # Last resort: requestSubmit() on the form itself.
    try:
        frame.evaluate(
            """([formKey, formIdx]) => {
              let form = document.querySelector(
                '[data-dl-form="' + formKey + '"]');
              if (!form && formIdx >= 0)
                form = document.querySelectorAll('form')[formIdx];
              if (form && form.tagName === 'FORM') form.requestSubmit();
            }""",
            [form.get("key", ""), form["index"]],
        )
        report.log("Submitted via form.requestSubmit() fallback.")
        return True
    except Exception:
        return False


def success_patterns_present(text: str) -> set[int]:
    """Indexes of SUCCESS_PATTERNS matched by `text` (case-insensitive)."""
    low = text.lower()
    return {i for i, pattern in enumerate(SUCCESS_PATTERNS)
            if re.search(pattern, low)}


def url_suggests_confirmation(url: str, before_url: str) -> bool:
    """True when the post-submit URL looks like a thank-you page.

    Corroboration only: a confirmation-style URL is never, by itself,
    a CONFIRMED outcome (Dec 20, 2026 review: URL-only confirmation
    could repeat the Bill Smith false positive).
    """
    return url.lower() != before_url.lower() and bool(re.search(
        r"thank|confirm|success|submitted|received", url.lower()))


def no_text_confirmation_outcome(url_hint: bool, url: str,
                                 form_gone: bool,
                                 url_changed: bool) -> tuple[str, str]:
    """Outcome when no explicit success wording appeared after submit.

    CONFIRMED is unreachable here by construction: without success
    text the strongest honest outcome is SUBMITTED_UNCONFIRMED.
    """
    if url_hint:
        return ("SUBMITTED_UNCONFIRMED",
                f"Redirected to confirmation-style URL ({url}) and "
                "the form is gone, but no explicit success wording "
                "was observed; a URL alone is not counted as "
                "confirmation.")
    if url_changed and form_gone:
        return ("SUBMITTED_UNCONFIRMED",
                f"Page navigated to {url} and the form is gone, "
                "but no explicit success message was observed.")
    if form_gone:
        return ("SUBMITTED_UNCONFIRMED",
                "Form disappeared after submit but no explicit success "
                "message was observed.")
    return ("SUBMITTED_UNCONFIRMED",
            "Submit was clicked; form remained visible with no success "
            "or error message observed within the wait window.")


def check_confirmation(page: Page, before_url: str,
                       wait_seconds: int = 25,
                       before_text: str = "") -> tuple[str, str]:
    """
    Poll for confirmation evidence after submit.
    Returns (outcome, evidence). CONFIRMED requires explicit success
    wording on the page — a thank-you style URL corroborates but
    never confirms by itself.

    Success wording that was already visible before the submit (generic
    contact-form instructions such as "a member of our team will…") is
    baseline text, not evidence: patterns matched in `before_text` are
    ignored, so only wording that appears after the submit can confirm.
    """
    baseline = success_patterns_present(before_text)
    deadline = time.time() + wait_seconds
    started = time.time()
    last_text = ""
    url_hint = False
    while time.time() < deadline:
        if url_suggests_confirmation(page.url, before_url):
            url_hint = True
        for frame in frames_of(page):
            text = visible_text(frame)
            last_text = text
            low = text.lower()
            for i, pattern in enumerate(SUCCESS_PATTERNS):
                if i in baseline:
                    continue
                m = re.search(pattern, low)
                if m:
                    start = max(0, m.start() - 60)
                    snippet = text[start:m.start() + 140] \
                        .replace("\n", " ").strip()
                    return "CONFIRMED", f"Success text on page: \"{snippet}\""
        # Poll fast at first: some platforms flash a thank-you in the
        # modal, then redirect within a second.
        page.wait_for_timeout(300 if time.time() - started < 6 else 1000)
    # No explicit confirmation wording. A confirmation-style URL is
    # recorded as corroboration in the evidence, never as CONFIRMED.
    still_has_form = find_lead_form(page) is not None
    if still_has_form:
        # Look for validation / error text near the form.
        errors = re.findall(
            r"(please (enter|provide|complete|fill)[^.]{0,80}|"
            r"(is|are) required|invalid (email|phone|zip)[^.]{0,40}|"
            r"something went wrong[^.]{0,60}|error[^.]{0,60})",
            last_text.lower(),
        )
        if errors:
            return ("BLOCKED",
                    f"Form still present with error text: "
                    f"{errors[0][0][:120]}")
    return no_text_confirmation_outcome(
        url_hint=url_hint and not still_has_form,
        url=page.url,
        form_gone=not still_has_form,
        url_changed=page.url != before_url,
    )


# --------------------------------------------------------------------------
# Browser setup — realistic profile, mild stealth
# --------------------------------------------------------------------------

STEALTH_SCRIPT = """
// Present as a normal desktop Chrome rather than an automation client.
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || { runtime: {} };
Object.defineProperty(navigator, 'languages',
  {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins',
  {get: () => [1, 2, 3, 4, 5]});
const originalQuery = window.navigator.permissions &&
  window.navigator.permissions.query;
if (originalQuery) {
  window.navigator.permissions.query = (parameters) =>
    parameters.name === 'notifications'
      ? Promise.resolve({state: Notification.permission})
      : originalQuery(parameters);
}
"""


def launch_browser(pw: Playwright, headed: bool,
                   executable_path: str | None,
                   proxy_server: str | None = None) -> Browser:
    kwargs: dict = {
        "headless": not headed,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
        ],
    }
    if executable_path:
        kwargs["executable_path"] = executable_path
    if proxy_server:
        kwargs["proxy"] = {"server": proxy_server}
    # Escape hatch for corporate/sandbox networks that need extra Chromium
    # flags (e.g. a pinned proxy CA). Unset on a normal network.
    extra = os.environ.get("DEALER_LEAD_CHROME_ARGS")
    if extra:
        kwargs["args"].extend(shlex.split(extra))
    # In sandboxed/container environments Chromium needs --no-sandbox.
    if os.environ.get("DEALER_LEAD_NO_SANDBOX") == "1" or \
            Path("/.dockerenv").exists():
        kwargs["args"].append("--no-sandbox")
    return pw.chromium.launch(**kwargs)


def new_context(browser: Browser) -> BrowserContext:
    # Match the UA's Chrome major version to the real browser so the
    # user-agent and client hints don't contradict each other.
    major = browser.version.split(".")[0]
    user_agent = (
        f"Mozilla/5.0 ({USER_AGENT_OS}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    context = browser.new_context(
        viewport={"width": 1440, "height": 900},
        user_agent=user_agent,
        locale="en-US",
        timezone_id="America/Chicago",
        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
    )
    context.add_init_script(STEALTH_SCRIPT)
    context.set_default_timeout(30000)
    return context


# --------------------------------------------------------------------------
# Main flow
# --------------------------------------------------------------------------

def run_once(homepage: str, headed: bool, screenshot_dir: Path | None,
             executable_path: str | None,
             proxy_server: str | None = None,
             on_step=None) -> RunReport:
    report = RunReport(homepage=homepage)
    report.on_step = on_step
    report.started_at = datetime.now(timezone.utc).isoformat()
    print(f"\n=== {homepage} ({'headed' if headed else 'headless'}) ===")

    with sync_playwright() as pw:
        browser = launch_browser(pw, headed, executable_path, proxy_server)
        context = new_context(browser)
        page = context.new_page()
        try:
            _run_flow(page, report)
        except Exception as exc:  # never crash without a report
            report.outcome = "BLOCKED"
            report.reason = f"unexpected error: {exc!r}"
            report.log(report.reason)
        finally:
            report.final_url = page.url
            if screenshot_dir is not None:
                try:
                    screenshot_dir.mkdir(parents=True, exist_ok=True)
                    name = (f"{slugify(urlparse(homepage).netloc)}-"
                            f"{report.outcome.lower()}.png")
                    path = screenshot_dir / name
                    page.screenshot(path=str(path), full_page=False)
                    report.screenshot = str(path)
                except Exception:
                    pass
            context.close()
            browser.close()
    report.finished_at = datetime.now(timezone.utc).isoformat()
    return report


def _run_flow(page: Page, report: RunReport) -> None:
    # -- 1. Homepage -------------------------------------------------------
    report.log("Opening homepage…")
    if not goto(page, report.homepage):
        report.outcome = "BLOCKED"
        if "ERR_HTTP_RESPONSE_CODE_FAILURE" in LAST_GOTO_ERROR:
            report.reason = ("bot wall on homepage: HTTP error response "
                             f"({LAST_GOTO_ERROR})")
        else:
            report.reason = f"homepage did not load ({LAST_GOTO_ERROR})"
        return
    dismiss_overlays(page, report)
    wall = detect_bot_wall(page)
    if not wall and LAST_GOTO_STATUS >= 400:
        # A bare 403/429 with no usable page is a bot wall in practice
        # (Cloudflare/DataDome), even when no challenge text renders.
        wall = f"HTTP {LAST_GOTO_STATUS} on homepage"
    if not wall and len(visible_text(page)) < 200:
        wall = "homepage rendered essentially blank"
    if wall:
        report.log(f"Possible bot wall on homepage ({wall}); "
                   "waiting and reloading once…")
        page.wait_for_timeout(5000)
        goto(page, report.homepage)
        dismiss_overlays(page, report)
        wall = detect_bot_wall(page)
        if not wall and LAST_GOTO_STATUS >= 400:
            wall = f"HTTP {LAST_GOTO_STATUS} on homepage"
        if not wall and len(visible_text(page)) < 200:
            wall = "homepage rendered essentially blank"
        if wall:
            report.outcome = "BLOCKED"
            report.reason = f"bot wall on homepage: {wall}"
            report.evidence = visible_text(page)[:300].replace("\n", " ")
            return
    report.platform_hint = detect_platform(page)
    report.dealer_zip = extract_dealer_zip(page)
    report.log(f"Platform hint: {report.platform_hint}; "
               f"dealer ZIP: {report.dealer_zip or 'not found yet'}")

    # -- 2/3. New-vehicle inventory, then pick a vehicle -------------------
    # Candidate inventory pages: the best homepage link first, then the
    # generic platform URL patterns. A candidate is only accepted once a
    # vehicle link is actually found on it — some platforms render the
    # listing late or sparsely, so a strict "looks like inventory" gate
    # produced false negatives (e.g. DealerOn searchnew.aspx).
    candidates: list[str] = []
    homepage_link = find_inventory_url(page, report)
    if homepage_link:
        candidates.append(homepage_link)
    origin = origin_of(report.homepage)
    for path in INVENTORY_PATH_GUESSES:
        candidate = origin + path
        if candidate not in candidates:
            candidates.append(candidate)

    inventory_url = None
    vehicle_url = None
    for candidate in candidates:
        if candidate != homepage_link:
            report.log(f"Trying inventory URL pattern: {candidate}")
        navigated = False
        if candidate == homepage_link:
            navigated = click_link_by_href(page, candidate, report)
            if navigated:
                report.log("Reached inventory by clicking the "
                           "homepage link.")
        if not navigated:
            if not goto(page, candidate):
                continue
            if LAST_GOTO_STATUS >= 400:
                report.log(f"Inventory candidate returned HTTP "
                           f"{LAST_GOTO_STATUS}; skipping.")
                continue
        dismiss_overlays(page, report)
        if detect_bot_wall(page):
            continue
        # Give JS-rendered listings a moment, then look for a vehicle.
        page.wait_for_timeout(1500)
        vehicle_url = find_vehicle_url(page, report)
        if vehicle_url:
            inventory_url = page.url
            break
        report.log("No vehicle link on that candidate; trying next.")
    if not inventory_url or not vehicle_url:
        report.outcome = "BLOCKED"
        report.reason = ("could not find a new-vehicle inventory page "
                         "with a vehicle details link")
        return
    report.inventory_url = inventory_url
    report.log(f"Inventory page: {report.inventory_url}")
    if not report.dealer_zip:
        report.dealer_zip = extract_dealer_zip(page)
    if not click_link_by_href(page, vehicle_url, report):
        if not goto(page, vehicle_url):
            report.outcome = "BLOCKED"
            report.reason = (f"vehicle details page did not load "
                             f"({LAST_GOTO_ERROR})")
            return
    dismiss_overlays(page, report)
    wall = detect_bot_wall(page)
    if wall:
        report.outcome = "BLOCKED"
        report.reason = f"bot wall on vehicle page: {wall}"
        return
    report.vehicle_url = page.url
    try:
        report.vehicle_title = page.evaluate(
            "() => (document.querySelector('h1')?.innerText || "
            "document.title || '').trim().slice(0, 160)")
    except Exception:
        report.vehicle_title = None
    text = visible_text(page)
    vin_match = re.search(r"\bVIN[:#\s]*([A-HJ-NPR-Z0-9]{17})\b", text, re.I)
    if vin_match:
        report.vehicle_vin = vin_match.group(1).upper()
    if not report.dealer_zip:
        report.dealer_zip = extract_dealer_zip(page)
    report.log(f"Vehicle: {report.vehicle_title} "
               f"(VIN {report.vehicle_vin or 'not visible'})")

    # -- 4. Lead form ------------------------------------------------------
    found = open_lead_form(page, report)
    if not found:
        report.outcome = "BLOCKED"
        report.reason = "no lead/inquiry form found on the vehicle page"
        return
    frame, form = found
    kinds = sorted({field_kind(f) for f in form["fields"]} - {None})
    report.form_description = (
        f"form fields: {', '.join(kinds)}"
        + (f"; action={form['action']}" if form["action"] else "")
        + ("; inside iframe" if frame is not page.main_frame else "")
    )
    report.log(f"Lead form: {report.form_description}")

    if not report.dealer_city and not report.dealer_state:
        report.dealer_city, report.dealer_state = \
            extract_dealer_location(page)
    problems = fill_lead_form(frame, form, report.dealer_zip, report,
                              dealer_city=report.dealer_city,
                              dealer_state=report.dealer_state)
    if problems:
        report.log(f"Fill problems: {'; '.join(problems)}")

    # -- 5. CAPTCHA gate ---------------------------------------------------
    state = captcha_state(page)
    if state == "checkbox":
        report.log("Explicit CAPTCHA checkbox present on the form.")
        if not try_captcha_checkbox(page, report):
            report.outcome = "BLOCKED"
            report.reason = ("CAPTCHA challenge on lead form could not be "
                             "passed with a normal checkbox click")
            return
        report.log("CAPTCHA token issued after checkbox click.")
    elif state == "invisible":
        report.log("Invisible CAPTCHA (v3/Turnstile) present; "
                   "submitting normally.")

    # -- 6. Submit + confirm ----------------------------------------------
    before_url = page.url
    # Baseline page text: success wording already visible pre-submit is
    # generic form copy, not confirmation evidence (see check_confirmation).
    before_text = "\n".join(visible_text(f) for f in frames_of(page))
    if not submit_form(page, frame, form, report):
        report.outcome = "BLOCKED"
        report.reason = "could not click a submit control on the form"
        return
    outcome, evidence = check_confirmation(page, before_url,
                                           before_text=before_text)
    report.outcome = outcome
    report.evidence = evidence
    if outcome == "BLOCKED":
        report.reason = evidence
    report.log(f"Outcome: {outcome} — {evidence}")


def print_summary(report: RunReport) -> None:
    print("\n--- Result ---")
    print(f"Homepage : {report.homepage}")
    print(f"Platform : {report.platform_hint}")
    print(f"Inventory: {report.inventory_url or '-'}")
    print(f"Vehicle  : {report.vehicle_title or '-'}")
    print(f"           {report.vehicle_url or '-'}")
    if report.vehicle_vin:
        print(f"VIN      : {report.vehicle_vin}")
    print(f"Form     : {report.form_description or '-'}")
    print(f"Outcome  : {report.outcome}")
    if report.reason:
        print(f"Reason   : {report.reason}")
    if report.evidence:
        print(f"Evidence : {report.evidence}")
    if report.screenshot:
        print(f"Screenshot: {report.screenshot}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Submit a test inquiry on a dealership website and "
                    "report whether the site confirmed receipt.")
    parser.add_argument("url", help="dealership homepage URL")
    parser.add_argument("--headed", action="store_true",
                        help="show the browser window (default: headless)")
    parser.add_argument("--screenshot-dir", default="screenshots",
                        help="directory for the end-of-run screenshot "
                             "(default: ./screenshots; use 'none' to skip)")
    parser.add_argument("--executable-path", default=None,
                        help="path to a Chrome/Chromium binary "
                             "(default: Playwright's bundled Chromium; "
                             "or set DEALER_LEAD_CHROME)")
    parser.add_argument("--proxy-server", default=None,
                        help="proxy URL for the browser, e.g. "
                             "http://127.0.0.1:8080 (or set "
                             "DEALER_LEAD_PROXY); not needed on a "
                             "normal network")
    parser.add_argument("--no-headed-retry", action="store_true",
                        help="do not retry headed if headless is blocked "
                             "before submitting")
    parser.add_argument("--json", action="store_true",
                        help="also print the full report as JSON")
    parser.add_argument("--report-file", default=None,
                        help="write the JSON report to this file")
    args = parser.parse_args(argv)

    url = args.url.strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    screenshot_dir = None if args.screenshot_dir.lower() == "none" \
        else Path(args.screenshot_dir)
    executable_path = args.executable_path or \
        os.environ.get("DEALER_LEAD_CHROME") or None
    proxy_server = args.proxy_server or \
        os.environ.get("DEALER_LEAD_PROXY") or None

    report = run_once(url, args.headed, screenshot_dir, executable_path,
                      proxy_server)

    # Layered fallback: many dealer platforms treat headless browsers
    # differently. If we were blocked *before* any submission happened,
    # one headed retry is safe (no duplicate lead risk) and often clears
    # the wall. Never retry after a submit — the outcome would be
    # ambiguous and a second lead could be sent.
    if (report.outcome == "BLOCKED" and not args.headed
            and not args.no_headed_retry
            and "bot wall" in report.reason):
        print("\nHeadless run hit a bot wall before submitting; "
              "retrying once with a headed browser…")
        try:
            retry = run_once(url, True, screenshot_dir, executable_path,
                             proxy_server)
            retry.steps = report.steps + [
                "[retry] headed retry after headless bot wall"
            ] + retry.steps
            report = retry
        except Exception as exc:
            print(f"Headed retry unavailable ({exc!r}); "
                  "keeping headless result.")

    print_summary(report)
    if args.json or args.report_file:
        data = asdict(report)
        data.pop("on_step", None)
        payload = json.dumps(data, indent=2)
        if args.json:
            print("\n" + payload)
        if args.report_file:
            Path(args.report_file).parent.mkdir(parents=True, exist_ok=True)
            Path(args.report_file).write_text(payload + "\n")

    return {"CONFIRMED": 0, "SUBMITTED_UNCONFIRMED": 2,
            "BLOCKED": 3}.get(report.outcome, 1)


if __name__ == "__main__":
    sys.exit(main())
