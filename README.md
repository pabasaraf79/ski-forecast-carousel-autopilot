# Ski Forecast Carousel Autopilot

A daily Instagram carousel for a ski town, built end to end: **NOAA forecast → computed facts → AI-written copy → 8 rendered slides → official Instagram Graph API carousel post**, with a one-line switch between *auto-post* and *approve-first*, and alerts when anything goes wrong.

It was built as a working proof for a "Daily Instagram carousel auto-posting (Make.com / Instagram API)" job. The Python code is a **reference implementation and test harness** for the logic that matters (the API sequence, retries, idempotency, number-checking). [`docs/MAKE_COM_MAPPING.md`](docs/MAKE_COM_MAPPING.md) shows how each stage maps onto Make.com modules.

![Contact sheet of the 8 generated slides](samples/output/2026-12-02/contact_sheet.jpg)

*Real output for Park City on Wed Dec 2 2026, generated from a captured NWS forecast (`samples/`). Nothing here was drawn by hand.*

## What it does

```mermaid
flowchart LR
    A[NWS gridpoint forecast] --> B[facts.py<br/>all numbers computed in code]
    B --> C{copywriter}
    C -->|LLM writes text| D[number guard:<br/>every figure must exist in the facts]
    C -->|guard fails 3x / LLM down| E[template copy + warning alert]
    D --> F[render.py<br/>8 slides, 1080x1350 JPEG]
    E --> F
    F --> G{APPROVAL_MODE}
    G -->|approve| H[preview to you<br/>approve / reject]
    G -->|auto| I[upload to public URL]
    H --> I
    I --> J[Instagram Graph API:<br/>8 child containers, carousel container,<br/>status poll, media_publish]
    J --> K[state.json + success note]
```

Design decisions worth knowing about:

- **The model never does arithmetic.** Snowfall totals, "powder morning", highs and lows are computed from the forecast in `facts.py` (including splitting NWS 6-hour blocks across local midnight). The LLM only phrases them, and `copywriter.py` rejects any copy containing a number that is not in the fact sheet. It retries with the rejection reason, then falls back to template copy and tells you.
- **Safe to re-run.** State is recorded per day. Running twice never double-posts, and if a run dies between "container created" and "published", the next run resumes that container instead of building a new one (or notices it is already live).
- **Failures are loud.** Every stage failure sends an alert that says which stage broke and what to do. A separate `watchdog` command alerts if nothing was posted by `POST_BY`, which catches the case where the scheduler itself never ran.
- **Stale data is refused.** If the forecast is older than `MAX_FORECAST_AGE_HOURS`, nothing is posted.
- **Approve or auto is one setting** (`APPROVAL_MODE`, or `--mode` per run). In approve mode you get the contact sheet and caption; `approve DATE` publishes, `reject DATE` discards.

## Try it (no accounts, no network)

```bash
pip install -r requirements.txt
python -m pytest                       # 77 tests, all offline

python -m ski_autopilot run --dry-run \
  --fixture samples/nws_gridpoint_SLC_113_169_captured_2026-12-02.json \
  --now 2026-12-02T13:00:00Z --out out
```

The dry run renders the real slides and prints the exact Graph API calls it *would* make. Sample logs for both modes are in [`samples/output/`](samples/output/).

## Go live

1. Instagram professional (Business or Creator) account, a Meta app, and a token with the content-publish permission. Put `IG_USER_ID` and `IG_ACCESS_TOKEN` in `.env`.
2. A public bucket (S3 or Cloudflare R2) for the slide images. Instagram's servers download each image from a public URL, so local files cannot be posted directly. Set `S3_BUCKET` and `PUBLIC_BASE_URL`. `pip install -r requirements-optional.txt`.
3. An alert channel: `SMTP_*` or `WEBHOOK_URL`. Live runs refuse to start without one, so failures cannot be silent.
4. Optional: an LLM key for the copy. Without it the deterministic template copy is used.
5. Schedule it (times are examples; the machine's clock should match `TIMEZONE`):

```cron
30 5 * * *  cd /opt/ski && python -m ski_autopilot run
 5 7 * * *  cd /opt/ski && python -m ski_autopilot watchdog
```

Start with `APPROVAL_MODE=approve` and switch to `auto` once you trust the output. Day-to-day operation and troubleshooting: [`docs/HANDOFF.md`](docs/HANDOFF.md).

## What has and has not been verified

Being direct about this, because a demo that overstates itself is worse than none.

| Verified | Not verified |
| --- | --- |
| Forecast parsing and all derived numbers, against a **real NWS response** captured for Park City (the fixture in `samples/`). | A **live** post to a real Instagram account. No test account or token was available while building this. The API sequence, parameters and error codes follow Meta's documentation and are exercised against an in-memory fake that mimics its responses. |
| The 8 slides render at 1080x1350 JPEG, under Instagram's 8 MB limit, and were inspected by eye (see the contact sheet). | A live call to the NWS API from the build environment (it was blocked there). The client code is tested with a scripted session; run `python -m ski_autopilot run --dry-run` without `--fixture` on your machine to confirm. |
| Retries, auth-error fail-fast, idempotency, crash recovery, approve/auto, watchdog and the number guard (77 tests). Three safeguards were deliberately broken to confirm the tests catch it. | A real LLM call. The retry/validation loop is tested with mocked replies; the prompt in `prompts/` is a stand-in for your own. |
| | Token refresh. Tokens expire on a schedule set by Meta; the pipeline alerts on an expired token but does not refresh it automatically. |

The first thing to do with real credentials is one real run (no `--dry-run`) in `approve` mode against a test account.

## Layout

```
ski_autopilot/   weather, facts, copywriter, render, hosting, instagram, notify, state, pipeline, CLI
prompts/         system prompt for the LLM copywriter (replace with your own voice)
tests/           77 offline tests
samples/         captured NWS data and the real generated output
docs/            HANDOFF.md (operating it) and MAKE_COM_MAPPING.md
```

Forecast data: NOAA/National Weather Service (US only, public domain). Not an official resort report.

MIT licensed.
