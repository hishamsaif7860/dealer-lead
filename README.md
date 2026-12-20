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
| `CONFIRMED` | The site showed an explicit success message after submit. A thank-you style redirect URL corroborates but never confirms by itself. | 0 |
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
   Div-based lead modals with no `<form>` element are inventoried too:
   visible fields outside any form are grouped by their modal/dialog
   container into pseudo-forms and filled/submitted identically.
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

**Confirmation detection.** After submit, the tool polls for up to 25 s for
explicit success text ("thank you", "we received your request", "we'll be
in touch", …) in the page or any iframe. Only wording that appears
*after* the submit earns `CONFIRMED` (success patterns already visible
beforehand are baselined out). A redirect to a thank-you/confirmation
URL is recorded as corroboration in the evidence but never confirms by
itself. Form-gone-but-no-message is `SUBMITTED_UNCONFIRMED`;
form-still-there-with-errors is `BLOCKED` with the error text quoted.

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

### Dec 19, 2026 — residential-connection run (10 sites)

Run from a residential connection against the 10 planned dealerships,
in order, one attempt per site (`--no-headed-retry`); no site was
repeated, and the four sites submitted in the Dec 14 sandbox pass
(Jupiter, Longo, Ray, Crown) were not revisited. Every outcome below
was verified against the run's final-state screenshot; where the
tool's own classification and the screenshot disagreed, the screenshot
won and the original report was left intact.

| # | Dealership | Outcome | Evidence (screenshot-verified) |
|---|------------|---------|--------------------------------|
| 1 | Classic Chevrolet | SUBMITTED_UNCONFIRMED | Final page: "There was a problem with your submission." — a submission error, not a receipt |
| 2 | Clay Cooley Chevrolet | BLOCKED | CAPTCHA challenge |
| 3 | Norm Reeves | BLOCKED | Reached a specific new Hyundai Elantra; no inquiry form found (root cause found and fixed — see Repairs) |
| 4 | Fletcher Jones | **CONFIRMED** | "Thank you for submitting your information." |
| 5 | Winter Haven Honda | BLOCKED | CAPTCHA challenge |
| 6 | Planet Ford 45 | SUBMITTED_UNCONFIRMED | Bonus Cash coupon acknowledgment; no explicit vehicle-inquiry receipt |
| 7 | Galpin Ford | BLOCKED | No inquiry form found |
| 8 | Victorville Chevrolet | BLOCKED | Homepage access denied |
| 9 | Chevrolet of Naperville | SUBMITTED_UNCONFIRMED | Final state was the vehicle page with a chat greeting; no receipt message |
| 10 | Bill Smith Buick GMC | SUBMITTED_UNCONFIRMED | The tool initially counted generic contact-form instructions as confirmation; screenshot review showed no explicit success message (false positive — see Repairs) |

**1 of 10 confirmed; 4 submitted but unconfirmed; 5 blocked.** The
five-confirmation target was not met. What the run does show: the
pipeline reached and submitted lead forms on 5 of 10 sites from a
residential connection, one site (Fletcher Jones) explicitly
acknowledged receipt, and the two tool errors the run exposed — a
confirmation false positive and a CTA-selection miss — were each
reproduced offline, fixed, and regression-tested (below). A summary of
the reviewed outcomes is in `results-local/dec19-matches.csv`; the
full per-site JSON reports and screenshots from this run are retained
with the run records.

### Repairs from the Dec 19 review (offline-verified)

1. **Confirmation false positive (Bill Smith).** Generic contact-form
   copy visible *before* submit ("a member of our team will…")
   matched a success pattern, so the run initially reported 2
   confirmations. Screenshot review corrected the count to 1.
   `check_confirmation()` now snapshots the success patterns already
   visible before submit and only counts wording that appears
   afterward. A regression test covers the generic-copy baseline and a
   genuine thank-you positive case.
2. **CTA label collision (Norm Reeves).** The run reached a specific
   new Hyundai Elantra, but the vehicle page carried two distinct
   "Contact Us" controls sharing one label. The tool tried the first
   and excluded the second because tried-CTAs were tracked by label
   text. Exclusion is now by element identity (frame + position), so
   a same-label control stays reachable. Reproduced in
   `tests/contact.html`; the regression test in `tests/test_contact.py`
   fails against label-keyed exclusion and passes with the fix,
   including a newsletter negative case.

### Dec 20, 2026 — improvement pass on the five blocked sites

The five sites blocked before any submit on Dec 19 were re-attempted
once each with the two repairs above in place (none had ever received
an inquiry, so this was not a repeat submission). All five remained
blocked; the combined result across the 10 unique dealerships is
unchanged: **1 confirmed, 4 submitted but unconfirmed, 5 blocked.**
The pass was still informative:

| Dealership | Outcome | Evidence (screenshot-reviewed) |
|------------|---------|--------------------------------|
| Norm Reeves | BLOCKED | The identity-keyed CTA fix worked live: attempts 2 and 3 on distinct "Contact Us" controls both fired (Dec 19 stopped after attempt 1). The pages they led to showed no detectable inquiry form. |
| Galpin Ford | BLOCKED | The inquiry modal **visibly opened** — Full Name, Email, Phone Number, and comments fields on screen ("A representative from our team will confirm availability.") — but the tool reported no form found: the modal is not a `<form>` element, and detection only inventoried form tags. Root cause identified from the screenshot; fixed below. |
| Victorville Chevrolet | BLOCKED | Homepage access denied again. |
| Clay Cooley Chevrolet | BLOCKED | CAPTCHA reported in the run log (not visible in the final screenshot). The detected form action was `/used-vehicles/` despite a new-vehicle selection — noted as a possible wrong-form selection. |
| Winter Haven Honda | BLOCKED | CAPTCHA reported in the run log (not visible in the final screenshot). Review also found the tool had auto-checked a telemarketing consent checkbox; no submission occurred. Fixed below. |

Reviewed outcomes are summarized in `results-local/dec20-matches.csv`.

### Repairs from the Dec 20 review

3. **Div-based modal detection (Galpin).** `form_inventory()` now also
   groups visible fields that live outside any `<form>` by their
   modal/dialog container into pseudo-forms, stamped for stable
   addressing so fill and submit work identically. Regression-tested
   end-to-end against `tests/modal.html`, a div-modal fixture modeled
   on the Galpin screenshot: detection, fill, consent handling,
   submit, and text-based confirmation all pass offline. This fix has
   not been re-run against Galpin live; it is reported as
   offline-verified, and Galpin's live outcome stays BLOCKED as
   observed.
4. **Marketing-consent guard (Winter Haven).** Required checkboxes
   are auto-checked only when they are not marketing consent:
   telemarketing/SMS/newsletter/promotional consent boxes are left
   unchecked and logged, even if marked required. A test lead is
   never opted into marketing contact.
5. **URL-only confirmation removed.** A thank-you style redirect URL
   previously earned `CONFIRMED` by itself — the same false-positive
   class as Bill Smith. Confirmation now requires explicit success
   wording; the URL is recorded as corroboration in the evidence for
   a `SUBMITTED_UNCONFIRMED` outcome.

Net verification state: the Norm Reeves identity fix is now
live-verified in behavior (attempts 2–3 fired; the site remains
blocked for a different reason). The Bill Smith baseline guard was
not exercised live on Dec 20 (no site reached submission). The three
Dec 20 repairs are offline-verified with regression tests. The
reported live count stays at the observed 1 confirmed — no repair is
counted as a result.

### Dec 14, 2026 — sandbox-environment pass (15 sites, for comparison)

Tested live on 2026-12-14 against 15 dealership sites (the 10 planned
plus 5 extended) from a datacenter-IP sandbox. One test inquiry per
site; a site where a submit was clicked is never retried. Outcomes use
the definitions above — `CONFIRMED` requires observed success
evidence, never an assumption. This pass is kept as the
environment comparison: most of its blocks were IP-reputation walls
that the Dec 19 residential run did not hit (e.g. Norm Reeves returned
a Cloudflare 403 here; on Dec 19 it loaded and the failure was the
CTA miss above — different failures, kept distinct).

| Site | Platform | Outcome | Evidence |
|------|----------|---------|----------|
| jupiterchev.com | DealerOn | SUBMITTED_UNCONFIRMED | Submit clicked; form remained, no success/error observed |
| longotoyota.com | DealerOn | SUBMITTED_UNCONFIRMED | Submit clicked; form remained, no success/error observed |
| classicchevrolet.com | Dealer Inspire | BLOCKED | Cloudflare HTTP 403 on inventory pages |
| galpinford.com | unknown | BLOCKED | No lead form found after CTA; retest: connection dropped (ERR_EMPTY_RESPONSE) |
| claycooleychevrolet.com | Dealer Inspire | BLOCKED | HTTP 403 on inventory pages |
| normreeves.com | Dealer Inspire | BLOCKED | Cloudflare "Sorry, you have been blocked" (headed retry also walled) |
| planetford45.com | unknown | BLOCKED | HTTP 403 bot wall (headed retry also walled) |
| fletcherjones.com | Dealer Inspire | BLOCKED | Cloudflare "Sorry, you have been blocked" (headed retry also walled) |
| winterhavenhonda.com | Dealer Inspire | BLOCKED | Cloudflare "Sorry, you have been blocked" (headed retry also walled) |
| victorvillechevrolet.com | Dealer.com | BLOCKED | Lead form reached and filled; CAPTCHA checkbox not passable by a normal click, so nothing was submitted |
| raychevrolet.com | DealerOn | SUBMITTED_UNCONFIRMED | Real submit button clicked; site redirected to /contactus.aspx, which rendered a 404 page — no confirmation observable |
| crowntoyota.com | DealerOn | SUBMITTED_UNCONFIRMED | Same DealerOn pattern: submit, redirect to /contactus.aspx 404 |
| heritagechevrolet.com | unknown | BLOCKED | Homepage connection dropped (ERR_EMPTY_RESPONSE) |
| chevroletofnaperville.com | DealerOn | BLOCKED | Inventory listings never rendered (testing-environment egress gate; see Blockers) |
| billsmithbuickgmc.com | DealerOn | BLOCKED | Inventory listings never rendered (testing-environment egress gate; see Blockers) |

**0 of 15 confirmed; 4 submitted but unconfirmed; 11 blocked.**
The pipeline reached a filled lead form on 5 sites and clicked submit
on 4. No site showed an observable confirmation: the two cleanest
submits (Ray Chevrolet, Crown Toyota) redirected to a DealerOn
confirmation route that rendered a 404 page, so they are reported
`SUBMITTED_UNCONFIRMED` rather than assumed successful. Per-site JSON
reports are in `results/` and final-state screenshots in `evidence/`.

## Blockers encountered

1. **Sandbox egress approvals (our testing environment, not the
   dealers).** The first live pass (Dec 11) saturated a domain-approval
   gate in our sandbox: 5/5 sites blocked, zero submissions. After the
   approvals were cleared (Dec 14), Chromium still could not load any
   site (`ERR_TUNNEL_CONNECTION_FAILED`) while `curl` worked: the
   sandbox proxy requires a proactive `Proxy-Authorization` header on
   CONNECT, which Chromium does not send. Fix: a small local proxy shim
   that injects the auth header upstream, used through the tool's
   documented `--proxy-server` option (the tool itself is unchanged
   for this; on a normal network no proxy is needed). Mid-pass, fresh
   dealer subresource domains generated new approval requests and the
   queue re-saturated — captured directly in a screenshot
   (`policy_denied`: "Too many approval requests are already pending
   for this task"). That gated the inventory data APIs on the last
   sites (listings never rendered). How this was checked: curl vs.
   Chromium CONNECT comparisons, proxy response bodies, and the
   screenshot evidence in `evidence/`.
2. **DealerOn confirmation route renders 404 after submit.** On Ray
   Chevrolet and Crown Toyota the tool opened the visible lead form,
   filled it, and clicked the real submit button ("let's talk"). Both
   sites then redirected to `/contactus.aspx`, which rendered "This
   page cannot be found." Whether the lead was recorded server-side
   cannot be observed from the browser, so both are reported
   `SUBMITTED_UNCONFIRMED` — the tool never upgrades an unobserved
   outcome to "confirmed," and never resubmits. Two earlier DealerOn
   runs (Jupiter, Longo) submitted through a hidden duplicate form
   via `requestSubmit()` with no observable effect; that failure drove
   the fixes in (4). How results were checked: 25 s confirmation
   polling for success text/redirects plus final-state screenshots.
3. **Platform bot walls against a datacenter IP.** All five Dealer
   Inspire sites returned Cloudflare blocks ("Sorry, you have been
   blocked … retail.websites.dealerinspire.com"), including on the
   tool's headed-browser retry — an IP-reputation wall, not a page
   logic failure. Victorville Chevrolet (Dealer.com) presented an
   explicit CAPTCHA checkbox on the lead form; one normal click (as a
   human would) did not produce a token, so the run stopped before
   submitting and reported `BLOCKED` — the tool does not use
   CAPTCHA-solving services or bypass tricks. These walls are
   expected to behave differently from a residential connection;
   that is stated as an expectation, not a measured result.
4. **Tool hardening driven by live testing.** Dec 11 offline testing
   caught a scoring bug pre-live and added the proxy option, bot-wall
   detection with headed retry, and the inventory-candidate vehicle
   check. Dec 14 live runs added: field-visibility-weighted form
   scoring (a visible form now decisively beats a hidden duplicate),
   bare-"Contact" CTA support with a header/nav penalty and a
   next-best-CTA walk (a nav "Contact" link once navigated away from
   the vehicle), scroll-to-reveal for lazy-rendered form sections,
   longer post-CTA polling, JS-clicking the form's real submit button
   before the `requestSubmit()` fallback, click-through navigation
   (clicking the homepage inventory link instead of a cold `goto`),
   required city/state filling from the dealer's own location
   (mirroring the ZIP rule), reporting of any required field left
   empty, and faster confirmation polling in the first seconds after
   submit. Offline heuristic tests pass after every change.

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

Offline tests for the scoring/classification heuristics, CTA
selection, and the Dec 19–20 regression cases (no network):
`tests/test_contact.py` (CTA identity, `tests/contact.html` fixture),
the confirmation-baseline case in `tests/test_heuristics.py`, and
`tests/test_detection.py` (div-modal detection end-to-end against
`tests/modal.html`, marketing-consent guard, URL-only confirmation):

```bash
python -m pytest tests/   # 20 tests
```
