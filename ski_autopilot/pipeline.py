"""Orchestration: weather -> facts -> copy -> slides -> (preview | publish), with one rule:
a day is never silently missed and never posted twice."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .copywriter import CarouselCopy, TemplateCopywriter
from .facts import Facts, StaleForecastError, build_facts
from .hosting import HostError, verify_image_url
from .instagram import AuthError
from .notify import Message
from .render import render_carousel
from .state import State
from .weather import Forecast, WeatherError

log = logging.getLogger(__name__)


@dataclass
class RunResult:
    status: str  # posted | already_posted | pending_approval | dry_run | rejected | ok | failed | missed
    date: str
    detail: str = ""
    media_id: str | None = None
    permalink: str | None = None
    slides: list[Path] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status not in {"failed", "missed"}


def _hint(exc: Exception) -> str:
    if isinstance(exc, AuthError):
        return ("Instagram rejected the access token or a permission is missing. Refresh/regenerate the token "
                "(docs/HANDOFF.md, 'Token expired'), then re-run. Nothing was posted.")
    if isinstance(exc, (WeatherError, StaleForecastError)):
        return "NWS data was unavailable or stale. This usually clears on its own: re-run in a few minutes."
    if isinstance(exc, HostError):
        return "Image upload or the public URL failed. Check the bucket policy and PUBLIC_BASE_URL (docs/HANDOFF.md)."
    return "Re-run `python -m ski_autopilot run`. It is safe to re-run: it will not double-post."


class Pipeline:
    def __init__(
        self,
        cfg,
        *,
        weather: Callable[[datetime], tuple[Forecast, dict[str, Any] | None]],
        copywriter,
        notifier,
        host,
        ig,
        state: State,
        out_root: Path,
        fallback=None,
        http: Any | None = None,
        verify_urls: bool = True,
    ) -> None:
        self.cfg, self.weather, self.copywriter = cfg, weather, copywriter
        self.notifier, self.host, self.ig, self.state = notifier, host, ig, state
        self.out_root = Path(out_root)
        self.fallback = fallback if fallback is not None else TemplateCopywriter(cfg.hashtags)
        self.http, self.verify_urls = http, verify_urls

    # ------------------------------------------------------------------ helpers
    def _day(self, now: datetime) -> str:
        return now.astimezone(ZoneInfo(self.cfg.timezone)).date().isoformat()

    def _send(self, subject: str, body: str, attachments: list[Path] | None = None) -> None:
        self.notifier.send(Message(subject, body, attachments or []))

    def _fail(self, stage: str, day: str, exc: Exception) -> RunResult:
        log.error("run for %s failed at stage '%s': %s", day, stage, exc, exc_info=True)
        self._send(
            f"[ski-forecast] FAILED at {stage} ({day})",
            f"Stage: {stage}\nDate: {day}\nError: {type(exc).__name__}: {exc}\n\nWhat to do: {_hint(exc)}",
        )
        return RunResult("failed", day, f"{stage}: {exc}")

    def _copy(self, facts: Facts, day: str) -> CarouselCopy:
        try:
            return self.copywriter.generate(facts)
        except Exception as exc:  # noqa: BLE001 - any AI-step failure must not stop the daily post
            if not self.cfg.copy_fallback:
                raise
            log.warning("AI copy failed (%s); using the template copy", exc)
            self._send(f"[ski-forecast] WARNING: AI copy failed ({day}), template copy used",
                       f"{type(exc).__name__}: {exc}\n\nThe post still goes out using the deterministic template.")
            return self.fallback.generate(facts)

    @staticmethod
    def _save_artifacts(out: Path, facts: Facts, copy: CarouselCopy, raw: dict[str, Any] | None, keep_raw: bool) -> None:
        (out / "facts.json").write_text(json.dumps(facts.to_dict(), indent=2), encoding="utf-8")
        (out / "copy.json").write_text(json.dumps(copy.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        (out / "caption.txt").write_text(copy.caption, encoding="utf-8")
        if raw is not None and keep_raw:
            (out / "forecast_raw.json").write_text(json.dumps(raw), encoding="utf-8")

    # ------------------------------------------------------------------ main entry points
    def run(self, now: datetime | None = None, *, dry_run: bool = False, mode: str | None = None) -> RunResult:
        now = now or datetime.now(timezone.utc)
        day = self._day(now)
        mode = mode or self.cfg.approval_mode
        if not dry_run and self.state.is_posted(day):
            log.info("%s: already posted, nothing to do", day)
            return RunResult("already_posted", day, "a post is already recorded for this date")
        if not dry_run and mode == "approve" and self.state.get_pending(day):
            return RunResult("pending_approval", day, "a preview is already waiting for approval")

        stage = "weather"
        try:
            forecast, raw = self.weather(now)
            stage = "facts"
            facts = build_facts(
                forecast, now, location=self.cfg.location_name, tz_name=self.cfg.timezone,
                ski_hours=(self.cfg.ski_start_hour, self.cfg.ski_end_hour),
                powder_min_in=self.cfg.powder_min_in, max_age_hours=self.cfg.max_forecast_age_hours,
            )
            stage = "copy"
            copy = self._copy(facts, day)
            log.info("copy source: %s", copy.source)
            stage = "render"
            out = self.out_root / day
            paths = render_carousel(facts, copy, out)
            self._save_artifacts(out, facts, copy, raw, keep_raw=not dry_run)

            if mode == "approve":
                stage = "preview"
                if not dry_run:
                    self.state.set_pending(day, out)
                self._send(
                    f"[ski-forecast] Approve today's post? ({day})",
                    f"A preview is ready and has NOT been posted.\n\nCaption:\n{copy.caption}\n\n"
                    f"Publish:  python -m ski_autopilot approve {day}\n"
                    f"Skip:     python -m ski_autopilot reject {day}\n\nSlides: {out}",
                    [out / "contact_sheet.jpg"],
                )
                return RunResult("dry_run" if dry_run else "pending_approval", day,
                                 "preview sent; waiting for approval", slides=paths)

            stage = "publish"
            return self._publish(day, paths, copy.caption, dry_run)
        except Exception as exc:  # noqa: BLE001
            return self._fail(stage, day, exc)

    def _publish(self, day: str, paths: list[Path], caption: str, dry_run: bool) -> RunResult:
        creation_id: str | None = None
        inflight = None if dry_run else self.state.get_inflight(day)
        if inflight:  # an earlier run built the container but never confirmed the publish
            status = self.ig.container_status(inflight)
            if status == "PUBLISHED":
                self.state.mark_posted(day, None, None, inflight)
                log.warning("%s: container %s was already published; recorded, not re-posted", day, inflight)
                return RunResult("posted", day, "recovered: the post was already live", slides=paths)
            if status == "FINISHED":
                creation_id = inflight
            else:
                log.warning("%s: discarding stale container %s (status %s)", day, inflight, status)
                self.state.clear_inflight(day)

        if creation_id is None:
            urls = [self.host.upload(p, f"{day}/{p.name}") for p in paths]
            if not dry_run and self.verify_urls:
                for url in urls:
                    verify_image_url(url, self.http)
            creation_id = self.ig.prepare_carousel(urls, caption)
            if not dry_run:
                self.state.set_inflight(day, creation_id)

        post = self.ig.publish(creation_id)
        if not dry_run:
            self.state.mark_posted(day, post.media_id, post.permalink, creation_id)
            if self.cfg.notify_on_success:
                self._send(f"[ski-forecast] Posted ({day})", f"Carousel published.\n{post.permalink or '(link unavailable)'}")
        return RunResult("dry_run" if dry_run else "posted", day, "carousel published" if not dry_run else "dry run complete",
                         media_id=post.media_id, permalink=post.permalink, slides=paths)

    def approve(self, day: str) -> RunResult:
        pending = self.state.get_pending(day)
        if not pending:
            return RunResult("failed", day, "nothing is pending approval for this date")
        stage = "publish"
        try:
            out = Path(pending["dir"])
            paths = [out / f"slide_{i}.jpg" for i in range(1, 9)]
            missing = [p.name for p in paths if not p.exists()]
            if missing:
                raise FileNotFoundError(f"preview files are gone: {', '.join(missing)}")
            caption = (out / "caption.txt").read_text(encoding="utf-8")
            return self._publish(day, paths, caption, dry_run=False)
        except Exception as exc:  # noqa: BLE001
            return self._fail(stage, day, exc)

    def reject(self, day: str) -> RunResult:
        if not self.state.get_pending(day):
            return RunResult("failed", day, "nothing is pending approval for this date")
        self.state.mark_rejected(day)
        self._send(f"[ski-forecast] Skipped ({day})", "The pending post was rejected and will not be published.")
        return RunResult("rejected", day, "pending post discarded")

    def watchdog(self, now: datetime | None = None) -> RunResult:
        """Run on its own schedule after the posting time: catches 'the scheduler never fired at all'."""
        now = now or datetime.now(timezone.utc)
        tz = ZoneInfo(self.cfg.timezone)
        local = now.astimezone(tz)
        day = local.date().isoformat()
        hour, minute = (int(x) for x in self.cfg.post_by.split(":"))
        if local < datetime.combine(local.date(), dtime(hour, minute), tzinfo=tz):
            return RunResult("ok", day, f"before the {self.cfg.post_by} deadline")
        if self.state.is_posted(day):
            return RunResult("ok", day, "posted")
        if self.state.get_pending(day):
            self._send(f"[ski-forecast] Waiting for your approval ({day})",
                       f"It is past {self.cfg.post_by} and today's preview is still unapproved.\n"
                       f"Publish: python -m ski_autopilot approve {day}")
            return RunResult("pending_approval", day, "preview still unapproved after the deadline")
        self._send(f"[ski-forecast] NOTHING POSTED by {self.cfg.post_by} ({day})",
                   "No post, preview or error was recorded today. The scheduler may not have run.\n"
                   "Run: python -m ski_autopilot run")
        return RunResult("missed", day, "no post recorded by the deadline")
