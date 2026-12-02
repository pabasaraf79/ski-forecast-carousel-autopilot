"""Slide + caption copy.

Two interchangeable copywriters share one validation step:

* ``LLMCopywriter``      - Claude (Anthropic Messages API) or OpenAI (Chat Completions), JSON in / JSON out.
* ``TemplateCopywriter`` - deterministic, no network. Used for dry-runs and as the safety-net fallback.

The guard that matters in production is ``validate_copy``: every number the model writes must
already exist in the facts block it was given. A model that "helpfully" rounds 2.7 in up to 3 in
(or invents 12 in) is rejected and retried, so a wrong snow total never reaches Instagram.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from .facts import Facts, fmt_in, wind_label
from .retry import retry

SLIDE_COUNT = 8
LIMITS = {"title": 38, "big": 14, "body": 150}
CAPTION_MAX = 2200  # Instagram caption limit
HASHTAG_MAX = 30  # Instagram hashtag limit
_NUM = re.compile(r"\d+(?:\.\d+)?")


class CopyValidationError(ValueError):
    """The copy breaks a hard rule (shape, length, or an invented number)."""


class CopyGenerationError(RuntimeError):
    """The model could not produce valid copy within the allowed attempts."""


@dataclass
class SlideCopy:
    title: str
    big: str = ""
    body: str = ""


@dataclass
class CarouselCopy:
    slides: list[SlideCopy]
    caption: str
    source: str = "template"  # "template" | "llm"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "slides": [{"title": s.title, "big": s.big, "body": s.body} for s in self.slides],
            "caption": self.caption,
        }


# ----------------------------------------------------------------------------- validation
def _numbers(text: str) -> set[float]:
    return {float(n) for n in _NUM.findall(text)}


def ungrounded_numbers(text: str, facts_text: str) -> list[str]:
    allowed = _numbers(facts_text)
    return sorted({n for n in _NUM.findall(text) if float(n) not in allowed})


def validate_copy(data: Any, facts_text: str, source: str) -> CarouselCopy:
    errors: list[str] = []
    if not isinstance(data, dict):
        raise CopyValidationError("top-level JSON must be an object")
    slides_raw = data.get("slides")
    if not isinstance(slides_raw, list) or len(slides_raw) != SLIDE_COUNT:
        raise CopyValidationError(f"'slides' must be a list of exactly {SLIDE_COUNT} items")

    slides: list[SlideCopy] = []
    for i, item in enumerate(slides_raw, start=1):
        if not isinstance(item, dict):
            errors.append(f"slide {i}: must be an object")
            continue
        title = str(item.get("title", "")).strip()
        big = str(item.get("big", "") or "").strip()
        body = str(item.get("body", "") or "").strip()
        if not title:
            errors.append(f"slide {i}: title is empty")
        for field, value in (("title", title), ("big", big), ("body", body)):
            if len(value) > LIMITS[field]:
                errors.append(f"slide {i}: {field} is {len(value)} chars (max {LIMITS[field]})")
        bad = ungrounded_numbers(f"{title} {big} {body}", facts_text)
        if bad:
            errors.append(f"slide {i}: numbers not in the facts: {', '.join(bad)}")
        slides.append(SlideCopy(title, big, body))

    caption = str(data.get("caption", "")).strip()
    if not caption:
        errors.append("caption is empty")
    if len(caption) > CAPTION_MAX:
        errors.append(f"caption is {len(caption)} chars (max {CAPTION_MAX})")
    if caption.count("#") > HASHTAG_MAX:
        errors.append(f"caption has {caption.count('#')} hashtags (max {HASHTAG_MAX})")
    bad_caption = ungrounded_numbers(caption, facts_text)
    if bad_caption:
        errors.append(f"caption: numbers not in the facts: {', '.join(bad_caption)}")

    if errors:
        raise CopyValidationError("; ".join(errors))
    return CarouselCopy(slides=slides, caption=caption, source=source)


# ----------------------------------------------------------------------------- template copy
class TemplateCopywriter:
    """Deterministic copy straight from the facts. Boring on purpose: it is the safety net."""

    def __init__(self, hashtags: str = "") -> None:
        self.hashtags = hashtags

    def generate(self, facts: Facts) -> CarouselCopy:
        t = facts.today_facts
        first_snow = facts.first_snow_day()
        peak = facts.peak_day()
        pm = facts.powder_day
        last = facts.days[-1]

        # 1 cover
        if pm:
            cover_big = f"Powder {pm.short}"
            cover_body = (
                f"Storm arrives {first_snow.short if first_snow else pm.short}. "
                f"Best powder morning: {pm.label} ({fmt_in(facts.powder_in)} in overnight)."
            )
        elif first_snow:
            cover_big = "Snow Incoming"
            cover_body = f"First flakes {first_snow.label}. {fmt_in(facts.snow_7d_in)} in over the next 7 days."
        else:
            cover_big = "Dry Stretch"
            cover_body = "No measurable snow in the 7-day forecast."

        # 2 today
        today_body = f"{t.sky} at the base. Gusts up to {t.gust_mph} mph. Precip chance {t.pop_pct}%."

        # 3 snow totals
        next_24 = (
            "No new snow in the next 24 hours"
            if facts.snow_24h_in < 0.05
            else f"{fmt_in(facts.snow_24h_in)} in in the next 24 hours"
        )
        snow_body = (
            f"{next_24}, {fmt_in(facts.snow_72h_in)} in "
            f"through {facts.horizon_72h_short}, {fmt_in(facts.snow_7d_in)} in over 7 days."
        )

        # 4 wind
        wind_body = f"{wind_label(t.gust_mph)} today. Average wind {t.wind_mph} mph, gusts up to {t.gust_mph} mph."

        # 5 next 3 days
        nxt = facts.next_days(3)
        snowy = [d for d in nxt if d.snow_in >= 0.2]
        if snowy:
            outlook = f"Snow shows up {snowy[0].label}: {fmt_in(snowy[0].snow_in)} in."
        else:
            outlook = "No snow in sight for the next 3 days."

        # 6 chart
        if peak.snow_in >= 0.1:
            chart_big = f"{peak.short} {fmt_in(peak.snow_in)}\""
            chart_body = (
                f"Biggest day: {peak.label} with {fmt_in(peak.snow_in)} in. "
                f"{fmt_in(facts.snow_7d_in)} in total through {last.label}."
            )
        else:
            chart_big = "Dry week"
            chart_body = f"No measurable snow in the forecast through {last.label}."

        # 7 pick
        if pm:
            pick_big = pm.short
            pick_body = f"Best powder morning: {pm.label}, {fmt_in(facts.powder_in)} in of fresh snow before 8:00."
        elif facts.bluebird_day:
            bb = facts.bluebird_day
            pick_big = bb.short
            pick_body = f"Best bluebird day: {bb.label}. {bb.sky}, gusts only {bb.gust_mph} mph."
        else:
            pick_big = "Stay Flexible"
            pick_body = "No standout day yet. Check back tomorrow."

        slides = [
            SlideCopy(f"{facts.location} Ski Forecast", cover_big, cover_body),
            SlideCopy("Today on the Mountain", f"{t.high_f}°/{t.low_f}°", today_body),
            SlideCopy("New Snow Totals", f"{fmt_in(facts.snow_72h_in)}\"", snow_body),
            SlideCopy("Wind & Lifts", f"{t.gust_mph} mph", wind_body),
            SlideCopy("Next 3 Days", "", outlook),
            SlideCopy("7-Day Snow Outlook", chart_big, chart_body),
            SlideCopy("Skier's Pick", pick_big, pick_body),
            SlideCopy(
                "See You Tomorrow",
                "Follow",
                "Fresh forecast every morning. Data: NOAA/NWS. Not an official resort report.",
            ),
        ]
        caption = (
            f"{facts.location} ski forecast for {facts.date_label}\n\n"
            f"{cover_body}\n"
            f"Today: {t.high_f}F/{t.low_f}F, {t.sky.lower()}, gusts up to {t.gust_mph} mph.\n"
            f"New snow: {fmt_in(facts.snow_24h_in)} in (24 hours), {fmt_in(facts.snow_72h_in)} in "
            f"(through {facts.horizon_72h_short}), {fmt_in(facts.snow_7d_in)} in (7 days).\n\n"
            f"Data: NOAA/NWS. Not an official resort report.\n\n{self.hashtags}"
        ).strip()
        return validate_copy({"slides": [s.__dict__ for s in slides], "caption": caption}, facts.to_prompt_text(), "template")


# ----------------------------------------------------------------------------- LLM copy
def extract_json(text: str) -> Any:
    """Models sometimes wrap JSON in prose or code fences; take the outermost {...}."""
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise CopyValidationError("no JSON object found in the model reply")
    try:
        return json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise CopyValidationError(f"reply is not valid JSON: {exc}") from exc


class _TransientHTTP(CopyGenerationError):
    pass


class LLMCopywriter:
    def __init__(
        self,
        *,
        provider: str,
        api_key: str,
        model: str,
        system_prompt: str,
        session: Any | None = None,
        attempts: int = 3,
        timeout: float = 60.0,
        sleep=time.sleep,
    ) -> None:
        if provider not in {"anthropic", "openai"}:
            raise ValueError(f"unknown provider {provider!r}")
        if not api_key or not model:
            raise CopyGenerationError(f"{provider} API key and model name are required")
        self.provider, self.api_key, self.model = provider, api_key, model
        self.system_prompt = system_prompt
        self.session = session or requests.Session()
        self.attempts, self.timeout, self.sleep = attempts, timeout, sleep

    @classmethod
    def from_config(cls, cfg, session: Any | None = None) -> "LLMCopywriter":
        prompt = Path(cfg.prompt_file).read_text(encoding="utf-8")
        if cfg.llm_provider == "anthropic":
            return cls(provider="anthropic", api_key=cfg.anthropic_api_key, model=cfg.anthropic_model,
                       system_prompt=prompt, session=session)
        return cls(provider="openai", api_key=cfg.openai_api_key, model=cfg.openai_model,
                   system_prompt=prompt, session=session)

    # -- one HTTP round trip ------------------------------------------------
    def _complete(self, messages: list[dict[str, str]]) -> str:
        def call() -> str:
            if self.provider == "anthropic":
                resp = self.session.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                             "content-type": "application/json"},
                    json={"model": self.model, "max_tokens": 1500, "system": self.system_prompt,
                          "messages": messages},
                    timeout=self.timeout,
                )
            else:
                resp = self.session.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}", "content-type": "application/json"},
                    json={"model": self.model, "response_format": {"type": "json_object"},
                          "messages": [{"role": "system", "content": self.system_prompt}, *messages]},
                    timeout=self.timeout,
                )
            if resp.status_code == 429 or resp.status_code >= 500:
                raise _TransientHTTP(f"{self.provider} HTTP {resp.status_code}")
            if resp.status_code >= 400:
                raise CopyGenerationError(f"{self.provider} HTTP {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            if self.provider == "anthropic":
                return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            return data["choices"][0]["message"]["content"]

        return retry(call, attempts=3, is_retryable=lambda e: isinstance(e, (_TransientHTTP, requests.ConnectionError, requests.Timeout)),
                     sleep=self.sleep)

    def generate(self, facts: Facts) -> CarouselCopy:
        facts_text = facts.to_prompt_text()
        messages = [{"role": "user", "content": (
            "FACTS (the only source of truth - copy every number exactly as written):\n"
            f"{facts_text}\n\nReturn the JSON object only."
        )}]
        last_error = "unknown"
        for _ in range(self.attempts):
            reply = self._complete(messages)
            try:
                return validate_copy(extract_json(reply), facts_text, "llm")
            except CopyValidationError as exc:
                last_error = str(exc)
                messages += [
                    {"role": "assistant", "content": reply},
                    {"role": "user", "content": f"Rejected: {last_error}. Fix it and return the JSON only."},
                ]
        raise CopyGenerationError(f"model copy rejected after {self.attempts} attempts: {last_error}")
