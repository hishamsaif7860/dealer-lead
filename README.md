# Dealer Lead — test-inquiry automation

A command-line tool that, given **only a dealership homepage URL**:

1. opens the homepage,
2. finds and opens the **new-vehicle inventory** page,
3. picks a vehicle and opens its **details page (VDP)**,
4. finds the **lead/inquiry form** on that page, fills it with the test
   details below, and submits it,
5. reports whether the site **confirmed receipt** — with evidence.

Nothing about any specific dealership is hard-coded. Every step is driven by
generic heuristics (link text / URL patterns, form-field semantics) that work
across the common dealer website platforms (Dealer.com, DealerOn,
Dealer Inspire, CDK/Sincro, DealerFire, …).

The tool is a deterministic script. **Zero LLM calls at runtime** — it is not
an AI agent. (It was *built* with the help of a coding agent, as encouraged
in the brief.)

Test-lead details submitted:

| Field | Value |
|---|---|
| First name | `Test` |
| Last name | `Lead` |
| Phone | `847-654-3210` |
| Email | `test@gmail.com` |
| ZIP (if required) | the dealership's own ZIP, extracted from the site |

## How to run

Requires Python 3.10+.

```bash
git clone <this-repo>
cd dealer-lead
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium      # one-time browser download (~170 MB)

python dealer_lead.py https://www.example-dealer.com
```

Options:

```
python dealer_lead.py <homepage-url> [--headed]
                                     [--screenshot-dir DIR]   (default ./screenshots, "none" to skip)
                                     [--report-file report.json]
                                     [--json]
                                     [--no-headed-retry]
                                     [--executable-path /path/to/chrome]
```

Example output:

```
=== https://www.example-dealer.com (headless) ===
  Opening homepage…
  Platform hint: Dealer Inspire; dealer ZIP: 76051
  Inventory link found on homepage: "New Vehicles" -> https://…/new-vehicles/ (score 115)
  Inventory page: https://…/new-vehicles/
  Vehicle link found: "2026 Chevrolet Silverado 1500 LT" -> https://…/inventory/new-2026-… (score 110)
  Vehicle: New 2026 Chevrolet Silverado 1500 LT (VIN 1GCUKDE81TZ567156)
  Clicking CTA "Check Availability" to open the lead form (attempt 1).
  Lead form opened after CTA click.
  Lead form: form fields: email, first_name, last_name, phone, zip
  Filled fields: first_name, last_name, phone, email, zip
  Invisible CAPTCHA (v3/Turnstile) present; submitting normally.
  Clicked submit control: "submit"
  Outcome: CONFIRMED — Success text on page: "Thank you! We received your request…"

--- Result ---
…
Outcome  : CONFIRMED
Evidence : Success text on page: "Thank you! …"
Screenshot: screenshots/www-example-dealer-com-confirmed.png
```

### Outcomes and exit codes

| Outcome | Meaning | Exit code |
|---|---|---|
| `CONFIRMED` | The site showed an explicit success message or a thank-you page after submit. | 0 |
| `SUBMITTED_UNCONFIRMED` | The form was submitted but no explicit confirmation could be observed. Reported as such — never upgraded to "confirmed" on a guess. | 2 |
| `BLOCKED` | Something stopped the run before a confirmed submit (bot wall, CAPTCHA, no form found, …). The reason is always printed. | 3 |

A screenshot of the final page state is saved per run, and `--report-file`
writes the full structured report (URLs visited, vehicle, VIN, form fields,
outcome, evidence, step log) as JSON.

## How it works

**Browser profile.** Playwright driving Chromium with a realistic desktop
profile: viewport, locale `en-US`, timezone, `Accept-Language`, and a
user-agent whose Chrome major version matches the actual browser (so the UA
and client hints don't contradict each other). Small stealth tweaks remove
the usual automation tells (`navigator.webdriver`, missing `window.chrome`,
empty plugin list).

**Finding the inventory page.** All homepage links are scored by URL pattern
(`/new-inventory`, `/new-vehicles/`, `/inventory/new`, `/searchnew.aspx`, …)
and link text ("New Inventory", "Shop New", …), with penalties for
used/service/finance/etc. and off-site links. The winner must actually look
like an inventory listing (multiple vehicle links / filter UI); otherwise the
tool falls back to trying generic platform URL patterns derived from the
homepage origin.

**Picking a vehicle.** Links on the inventory page are scored as VDP
candidates: `/new/<Make>/<year>-…`, `/inventory/new-<year>-<make>-…-<VIN>/`,
`/VehicleDetails/new-…`, VIN-shaped slugs, year+make in path/text. Used,
certified, and category/search links are rejected. The page is scrolled
first so lazy-loaded cards exist in the DOM.

**Finding and filling the form.** Strategy ladder:

1. A lead form already visible on the VDP (scored by field semantics:
   email + phone + name fields, minus search/newsletter/finance forms).
2. Click the best CTA — "Check Availability", "Get ePrice", "Unlock Price",
   "Request Info", "Schedule Test Drive", … (call/chat/trade/finance CTAs
   are excluded) — then look again, handling modals, slide-ins, iframes,
   and full-page navigations. Up to three CTAs are tried.
3. Fields are classified by type/name/id/label/placeholder/autocomplete
   (`firstName`, `lead-first-name`, "Postal Code", …) and filled with the
   test details, dispatching real `input`/`change` events. The dealership
   ZIP comes from schema.org JSON-LD or the address in the page footer.
   Required selects/checkboxes get sensible values (e.g. contact preference
   = Email); optional marketing opt-ins are left alone; comments are left
   blank unless mandatory.

**Overlays.** Cookie/consent banners, promo modals, and chat popups that
intercept clicks are dismissed before key clicks — conservatively, never
touching anything inside a form that has email/phone fields.

**CAPTCHA.** Invisible reCAPTCHA v3 / Turnstile: submit normally (a
realistic browser profile usually scores fine). Explicit "I'm not a robot"
checkbox: one normal click, exactly as a human would; if a token is issued,
proceed. If an image challenge appears, the run stops and reports
`BLOCKED` — no CAPTCHA-solving services, no bypass tricks.

**Bot walls.** Homepage/VDP text is checked for Cloudflare/DataDome/
PerimeterX-style challenges. First response: wait and reload once (JS
challenges often clear). If a headless run is still walled *before any
submission*, the tool retries once with a headed browser, which many dealer
platforms treat differently. It never retries after a submit — the outcome
would be ambiguous and a duplicate lead could be sent.

**Confirmation detection.** After submit, the tool polls for up to 25 s for:
a redirect to a thank-you/confirmation URL, or explicit success text
("thank you", "we received your request", "we'll be in touch", …) in the
page or any iframe. Only that evidence earns `CONFIRMED`. Form-gone-but-no-
message is `SUBMITTED_UNCONFIRMED`; form-still-there-with-errors is
`BLOCKED` with the error text quoted.

## Web front end

The same engine is also available as an end-to-end web app: paste a
dealership homepage URL and watch each step run live, ending in the
confirmation report with screenshot evidence.

```bash
python web_app.py            # http://localhost:8765
```

- **Run live** — runs `dealer_lead.run_once()` against the URL entered,
  streaming the step trace to the page as it happens.
- **Replay recorded run** — plays back a saved run from `results/`
  (step trace, outcome, and evidence screenshot) with no network needed.

`web_app.py` uses only the Python standard library and adds no behavior
to the engine: the agent underneath remains the deterministic,
zero-LLM-at-runtime script described above.

## Live test results

<!-- RESULTS-TABLE: filled in after the live test pass -->
_To be completed after the live test pass._

## Blockers encountered

<!-- BLOCKERS: filled in after the live test pass -->
_To be completed after the live test pass._

## Known limitations

- Sites that present a hard CAPTCHA image challenge or a press-and-hold bot
  check will be reported `BLOCKED`; the tool does not attempt to defeat
  access controls.
- Some platforms open the lead form in a third-party widget (chat/CRM
  iframe) with non-standard field naming; the field classifier covers the
  common patterns but exotic widgets may be missed.
- Confirmation is only as observable as the site makes it: a silent
  success (no message, no redirect) is reported `SUBMITTED_UNCONFIRMED`,
  not assumed.
- One vehicle and one form per run, by design.

## Tests

Offline unit tests for the scoring/classification heuristics (no network):

```bash
python tests/test_heuristics.py     # or: python -m pytest tests/
```
