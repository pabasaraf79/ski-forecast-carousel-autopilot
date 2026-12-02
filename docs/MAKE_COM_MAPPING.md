# Mapping the pipeline onto Make.com

The Python in this repo is the reference implementation: it pins down the logic, the Graph API call sequence and the failure handling, and it is tested. In Make.com the same stages become modules in one scenario, scheduled once a day.

I have **not** built or run the Make scenario for this repo. This document is the plan and the cost reasoning; the module names below are described by function, because exact module labels change between Make releases.

## Scenario layout

| # | Stage | Make.com building block | Notes |
| --- | --- | --- | --- |
| 1 | Schedule | Scheduler trigger, daily | Run early enough to leave time for approval. |
| 2 | Forecast | HTTP "Make a request" to `api.weather.gov/points/{lat},{lon}`, then its `forecastGridData` URL | NWS requires a `User-Agent` header with a contact. Free, US only. |
| 3 | Facts | Tools / Set variables, or one small code step | **The risky part to do in no-code.** Summing 6-hour snow blocks across local midnight, mm to inches, and "powder morning" are easy to get subtly wrong in formulas. Keep it in one place, ideally the code in this repo behind a webhook, or one carefully tested code step. |
| 4 | Copy | HTTP call to an LLM (or the provider's Make app) returning JSON | Add a **validation step**: a router that checks every number in the copy exists in the facts, and falls back to template text if not. This is what stops a model from inventing "12 inches". |
| 5 | Slide images | Image-template service (see below) called 8 times via an Iterator | Output must be JPEG, at most 8 MB, publicly reachable by URL. |
| 6 | Approval (optional toggle) | Email/Slack message with a link, then a webhook "Custom webhook" or a "Wait for approval" pattern | One scenario variable switches `auto` vs `approve`. |
| 7 | Publish | HTTP modules calling the Graph API (sequence below) | HTTP modules are used on purpose: the call sequence and status polling are fully explicit. |
| 8 | Failure handling | Error-handler route on every module, sending an alert | Plus a second small scenario as a watchdog ("was anything posted by 07:00?"). |

### Instagram publish sequence (identical in Python and Make)

1. For each slide: `POST /{ig-user-id}/media` with `image_url` and `is_carousel_item=true`.
2. `POST /{ig-user-id}/media` with `media_type=CAROUSEL`, `children` (the child IDs) and `caption`.
3. Poll `GET /{container-id}?fields=status_code` until `FINISHED` (stop on `ERROR` or `EXPIRED`).
4. `POST /{ig-user-id}/media_publish` with `creation_id`.

A carousel holds 2 to 10 items, JPEG only. Authentication errors should alert immediately and not retry; temporary and rate-limit errors can retry with backoff. The Python in `ski_autopilot/instagram.py` shows exactly which error codes fall into which group.

## Which tool generates the slide images, and why

Two sensible options. Both keep the **facts computed outside the image tool**, so the design tool only places numbers it is handed.

**Option A: a template service (Placid or Bannerbear), recommended for a Make-only build.**
Design the slide templates once in a visual editor, then Make fills text layers and gets back a hosted image URL. Both services have Make apps. Why: the client can restyle slides without touching code, and the output is already a public URL, which removes the separate image-hosting step (check the service's retention period for generated images, since Instagram only needs them at publish time). Cost: a paid plan sized to 8 images x about 31 days, roughly 250 renders a month.

**Option B: render in code (this repo uses Pillow).**
Full control over layout and charts (the 7-day snow chart is drawn from data), no per-image fee, and deterministic output. Why not default: it needs somewhere to run (a small server or a function) and the client cannot edit layouts without a developer.

My recommendation: start with Option A for a no-code owner, and keep Option B available if the design needs data-driven charts that the template service cannot draw.

## Expected monthly cost (approximate; confirm current pricing before quoting a client)

| Item | Estimate |
| --- | --- |
| Make.com (a daily run is about 30 operations, so roughly 1,000 a month) | Entry paid plan, about $9 to 12 |
| Slide images (Placid or Bannerbear, about 250 renders a month) | About $19 on the smaller plans, depending on the service |
| Instagram Graph API | Free |
| NWS forecast API | Free |
| LLM copy (one short call a day) | Under $1 |
| Image storage / CDN (only if Option B, or a service that does not host) | Cents, to a few dollars |
| **Total** | **Roughly $30 to 35 a month** with Option A; roughly $10 to 15 with Option B plus a small host |

These figures come from public pricing pages as I understood them at the time of writing, and pricing changes. Treat them as a budget range, and re-check before putting a number in a contract.

## What the Python repo proves for the Make build

- The exact API sequence and parameters, including polling and the idempotency rule (never publish a container twice).
- Which errors to retry and which to stop on.
- That the number-grounding check works, with tests, so the Make validation step has a precise specification.
- The facts maths, which can be reused as-is behind a webhook if the Make formulas get unwieldy.
