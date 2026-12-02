"""Configuration: everything comes from environment variables (optionally a local .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


class ConfigError(RuntimeError):
    """Raised with a human-readable list of what is missing."""


def load_dotenv(path: str | os.PathLike[str] = ".env") -> None:
    """Minimal .env loader (no dependency). Real environment variables win."""
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _s(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _f(name: str, default: float) -> float:
    raw = _s(name)
    return float(raw) if raw else default


def _i(name: str, default: int) -> int:
    raw = _s(name)
    return int(raw) if raw else default


def _b(name: str, default: bool) -> bool:
    raw = _s(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    # --- where / when -----------------------------------------------------
    location_name: str = "Park City"
    lat: float = 40.6514
    lon: float = -111.5080
    timezone: str = "America/Denver"
    ski_start_hour: int = 8  # "ski hours" window used for wind / cloud / precip chance
    ski_end_hour: int = 16
    powder_min_in: float = 2.0  # overnight snow needed to call a "powder morning"
    max_forecast_age_hours: float = 24.0  # refuse to post a stale forecast
    post_by: str = "07:00"  # local time; the watchdog alerts if nothing is posted by then

    # --- behaviour --------------------------------------------------------
    approval_mode: str = "auto"  # "auto" = fully automatic, "approve" = preview first
    hashtags: str = "#parkcity #parkcityutah #skiutah #skiforecast #snowreport #powder"
    notify_on_success: bool = True

    # --- weather ----------------------------------------------------------
    nws_user_agent: str = ""  # NWS asks for "app name, contact email"

    # --- AI copy ----------------------------------------------------------
    llm_provider: str = "anthropic"  # "anthropic" | "openai"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-5-5"
    openai_api_key: str = ""
    openai_model: str = ""
    prompt_file: str = "prompts/forecast_prompt.md"
    copy_fallback: bool = True  # fall back to the deterministic template copy + alert

    # --- Instagram (official Graph API) -----------------------------------
    ig_user_id: str = ""
    ig_access_token: str = ""
    graph_host: str = "https://graph.facebook.com"  # or https://graph.instagram.com
    graph_version: str = "v22.0"  # keep in ONE place; bump to Meta's current version

    # --- image hosting (Instagram fetches images from a public URL) -------
    s3_bucket: str = ""
    s3_prefix: str = "ski-forecast"
    public_base_url: str = ""  # e.g. https://cdn.example.com

    # --- alerts / previews ------------------------------------------------
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = ""
    mail_to: str = ""  # comma-separated; an email-to-SMS gateway address works for texts
    webhook_url: str = ""  # Slack / Discord / Make webhook for alerts

    # --- paths ------------------------------------------------------------
    state_dir: str = "state"
    out_dir: str = "out"

    @classmethod
    def from_env(cls) -> "Config":
        d = cls()
        return cls(
            location_name=_s("LOCATION_NAME", d.location_name),
            lat=_f("LAT", d.lat),
            lon=_f("LON", d.lon),
            timezone=_s("TIMEZONE", d.timezone),
            ski_start_hour=_i("SKI_START_HOUR", d.ski_start_hour),
            ski_end_hour=_i("SKI_END_HOUR", d.ski_end_hour),
            powder_min_in=_f("POWDER_MIN_IN", d.powder_min_in),
            max_forecast_age_hours=_f("MAX_FORECAST_AGE_HOURS", d.max_forecast_age_hours),
            post_by=_s("POST_BY", d.post_by),
            approval_mode=_s("APPROVAL_MODE", d.approval_mode).lower(),
            hashtags=_s("HASHTAGS", d.hashtags),
            notify_on_success=_b("NOTIFY_ON_SUCCESS", d.notify_on_success),
            nws_user_agent=_s("NWS_USER_AGENT"),
            llm_provider=_s("LLM_PROVIDER", d.llm_provider).lower(),
            anthropic_api_key=_s("ANTHROPIC_API_KEY"),
            anthropic_model=_s("ANTHROPIC_MODEL", d.anthropic_model),
            openai_api_key=_s("OPENAI_API_KEY"),
            openai_model=_s("OPENAI_MODEL"),
            prompt_file=_s("PROMPT_FILE", d.prompt_file),
            copy_fallback=_b("COPY_FALLBACK", d.copy_fallback),
            ig_user_id=_s("IG_USER_ID"),
            ig_access_token=_s("IG_ACCESS_TOKEN"),
            graph_host=_s("GRAPH_HOST", d.graph_host),
            graph_version=_s("GRAPH_API_VERSION", d.graph_version),
            s3_bucket=_s("S3_BUCKET"),
            s3_prefix=_s("S3_PREFIX", d.s3_prefix),
            public_base_url=_s("PUBLIC_BASE_URL"),
            smtp_host=_s("SMTP_HOST"),
            smtp_port=_i("SMTP_PORT", d.smtp_port),
            smtp_user=_s("SMTP_USER"),
            smtp_password=_s("SMTP_PASSWORD"),
            mail_from=_s("MAIL_FROM"),
            mail_to=_s("MAIL_TO"),
            webhook_url=_s("WEBHOOK_URL"),
            state_dir=_s("STATE_DIR", d.state_dir),
            out_dir=_s("OUT_DIR", d.out_dir),
        )

    # ------------------------------------------------------------------
    def require(self, *env_to_attr: tuple[str, str]) -> None:
        """Fail early with ONE message listing every missing setting."""
        missing = [env for env, attr in env_to_attr if not getattr(self, attr)]
        if missing:
            raise ConfigError("Missing required settings: " + ", ".join(missing))

    def require_live_publish(self) -> None:
        self.require(
            ("IG_USER_ID", "ig_user_id"),
            ("IG_ACCESS_TOKEN", "ig_access_token"),
            ("S3_BUCKET", "s3_bucket"),
            ("PUBLIC_BASE_URL", "public_base_url"),
        )

    def validate(self) -> None:
        if self.approval_mode not in {"auto", "approve"}:
            raise ConfigError(f"APPROVAL_MODE must be 'auto' or 'approve', got {self.approval_mode!r}")
        if self.llm_provider not in {"anthropic", "openai"}:
            raise ConfigError(f"LLM_PROVIDER must be 'anthropic' or 'openai', got {self.llm_provider!r}")
