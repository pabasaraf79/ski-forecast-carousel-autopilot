# Handoff: running and fixing the autopilot

One page for whoever owns this after delivery.

## How a normal day looks

1. Scheduler runs `python -m ski_autopilot run` (early morning, local time).
2. It fetches the forecast, computes the facts, gets the copy, renders 8 slides.
3. `APPROVAL_MODE=approve`: you get a message with the contact sheet and caption. Reply by running `approve DATE` or `reject DATE`.
   `APPROVAL_MODE=auto`: it uploads the slides, builds the carousel and publishes, then sends a "Posted" note (turn off with `NOTIFY_ON_SUCCESS=false`).
4. A second scheduler entry runs `python -m ski_autopilot watchdog` shortly after `POST_BY`. If nothing was posted (or a preview is still waiting), you get an alert. This covers the case where step 1 never ran at all.

Output for every day is kept in `out/<date>/` (slides, `caption.txt`, `copy.json`, `facts.json`), and `state/state.json` records what was posted.

## Switching modes

- Permanently: set `APPROVAL_MODE=auto` or `approve` in `.env`.
- One run only: `python -m ski_autopilot run --mode auto`.

## Re-running safely

Re-running the same day is always safe.

- Already posted: it says so and does nothing.
- A previous run stopped after creating the Instagram container but before publishing: the next run reuses that container, or detects that it is already live and just records it. It will not create a second post.
- Preview already waiting for approval: no second preview is sent.
- To force a different day for testing, use `--now 2026-12-02T13:00:00Z` with `--dry-run`.

## Alerts and what to do

Every alert names the stage that failed (`weather`, `facts`, `copy`, `render`, `preview`, `publish`; image upload happens inside `publish`) and says nothing was posted unless it states otherwise.

| Alert | Meaning | Fix |
| --- | --- | --- |
| `FAILED at weather` | NWS was unreachable or returned an unexpected format after 3 tries. | Usually transient. Re-run later. If it persists, check status.weather.gov. |
| `FAILED at facts` (stale forecast) | The forecast's own update time is older than `MAX_FORECAST_AGE_HOURS`. | Re-run later. Raise the limit only if you accept older data. |
| `WARNING` copy fell back to template | The model's text failed validation 3 times (for example it invented a number). | Post went out with template copy. Check `PROMPT_FILE` and the model name if it repeats. Set `COPY_FALLBACK=false` to fail instead of falling back. |
| `FAILED at publish` | See the two sections below. | |
| `NOTHING POSTED` (watchdog) | The deadline passed with no post. | Run `python -m ski_autopilot run` by hand, then check the scheduler. |
| `Waiting for your approval` | Approve mode and the preview was not answered. | `approve DATE` or `reject DATE`. |

## Token expired

Symptom: `FAILED at publish` with `AuthError` and an Instagram error code of 190 (or 102, 10, or a code in the 200s). Authentication errors are **never retried**, because retrying cannot fix them. Nothing was posted, and the same day can still be published after the fix.

1. Generate a new access token for the Instagram account in your Meta app.
2. Replace `IG_ACCESS_TOKEN` in `.env` (and `IG_USER_ID` only if the account changed).
3. Re-run `python -m ski_autopilot run`. For an approve-mode day that is already pending, run `approve DATE`.

How long a token lasts depends on how it was issued (for example, long-lived Instagram Login tokens last about 60 days and can be refreshed; Page-based tokens behave differently). Confirm which kind you have in Meta's documentation. This project does **not** refresh tokens automatically: it alerts you when one fails. If you want proactive refresh, add a monthly job for your token type.

Also check the app's permissions if the error mentions permission or "does not have permission": the publish permission must be granted for the account.

## Image upload or URL failures

Instagram's servers fetch each slide from a public URL, so a slide that uploaded fine but is not publicly readable will make the container fail.

The pipeline checks each uploaded URL (HTTP 200 and `image/jpeg`) before calling Instagram, and the alert says which one failed. Common causes:

- Bucket or object is not public, or the CDN in front of it is blocking the request.
- `PUBLIC_BASE_URL` does not match where `S3_BUCKET`/`S3_PREFIX` is actually served.
- Wrong or expired storage credentials (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`).

To test by hand: open the URL printed in the alert in a private browser window. If it loads there, Instagram can fetch it.

Instagram also requires JPEG, at most 8 MB per image, and 2 to 10 images per carousel. The renderer enforces the first two and the pipeline asserts the count.

## Rate limits

Meta's documentation lists a limit on API-published posts per 24 hours (50 at the time of writing; confirm the current figure). One post a day is nowhere near it. Temporary "rate limit" and "service unavailable" responses are retried with backoff and then reported.

## Changing the look or the voice

- Wording and tone: edit `prompts/forecast_prompt.md`. The number guard still applies to whatever the model writes.
- Layout, colours, slide order: `ski_autopilot/render.py`.
- Location: `LAT`, `LON`, `TIMEZONE`, `LOCATION_NAME`. The NWS covers the US only.
