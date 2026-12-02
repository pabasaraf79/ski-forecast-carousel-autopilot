"""Command line: python -m ski_autopilot run|approve|reject|watchdog"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import Config, ConfigError, load_dotenv
from .copywriter import LLMCopywriter, TemplateCopywriter
from .hosting import DryRunHost, S3Host
from .instagram import DryRunInstagram, InstagramClient
from .notify import OutboxNotifier, build_notifier
from .pipeline import Pipeline
from .state import State
from .weather import NWSClient, load_fixture

log = logging.getLogger("ski_autopilot")


def _parse_now(text: str | None) -> datetime | None:
    if not text:
        return None
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _no_weather(now):  # approve / reject / watchdog never fetch a forecast
    raise RuntimeError("this command does not fetch weather")


def build_pipeline(cfg: Config, *, command: str, dry_run: bool = False, fixture: str | None = None,
                   out_dir: str | None = None) -> Pipeline:
    cfg.validate()
    out_root = Path(out_dir or cfg.out_dir)
    builds_post = command == "run"
    publishes = command in {"run", "approve"}

    # weather + copy are only needed when building a new post
    weather, copywriter = _no_weather, TemplateCopywriter(cfg.hashtags)
    if builds_post:
        if fixture:
            weather = lambda now: load_fixture(fixture)  # noqa: E731
        else:
            client = NWSClient(cfg.nws_user_agent)
            weather = lambda now: client.fetch(cfg.lat, cfg.lon)  # noqa: E731
        key_ok = cfg.anthropic_api_key if cfg.llm_provider == "anthropic" else (cfg.openai_api_key and cfg.openai_model)
        if key_ok:
            copywriter = LLMCopywriter.from_config(cfg)
        else:
            log.warning("no LLM key configured: using the deterministic template copy")

    if dry_run:
        return Pipeline(cfg, weather=weather, copywriter=copywriter, notifier=OutboxNotifier(out_root / "outbox"),
                        host=DryRunHost(), ig=DryRunInstagram(), state=State(cfg.state_dir), out_root=out_root,
                        verify_urls=False)

    notifier = build_notifier(cfg)
    if not notifier.notifiers:
        raise ConfigError("Configure at least one alert channel (SMTP_HOST + MAIL_TO, or WEBHOOK_URL): "
                          "a failed day must never be silent")
    if publishes:
        cfg.require_live_publish()
        host = S3Host(cfg.s3_bucket, cfg.public_base_url, prefix=cfg.s3_prefix)
        ig = InstagramClient(cfg.ig_user_id, cfg.ig_access_token, host=cfg.graph_host, version=cfg.graph_version)
    else:
        host, ig = DryRunHost(), DryRunInstagram()
    return Pipeline(cfg, weather=weather, copywriter=copywriter, notifier=notifier, host=host, ig=ig,
                    state=State(cfg.state_dir), out_root=out_root)


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(prog="ski_autopilot", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="build today's carousel and post it (or send a preview)")
    run.add_argument("--dry-run", action="store_true", help="render everything, call nothing, post nothing")
    run.add_argument("--fixture", help="use a captured NWS gridpoint JSON instead of the live API")
    run.add_argument("--now", help="pretend it is this ISO time (testing), e.g. 2026-12-02T13:00:00Z")
    run.add_argument("--mode", choices=["auto", "approve"], help="override APPROVAL_MODE for this run")
    run.add_argument("--out", help="output folder (default OUT_DIR)")

    for name, text in (("approve", "publish a pending preview"), ("reject", "discard a pending preview")):
        p = sub.add_parser(name, help=text)
        p.add_argument("date", help="the post date, YYYY-MM-DD")
    sub.add_parser("watchdog", help="alert if nothing was posted by POST_BY")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    try:
        cfg = Config.from_env()
        pipe = build_pipeline(cfg, command=args.command, dry_run=getattr(args, "dry_run", False),
                              fixture=getattr(args, "fixture", None), out_dir=getattr(args, "out", None))
        if args.command == "run":
            result = pipe.run(_parse_now(args.now), dry_run=args.dry_run, mode=args.mode)
        elif args.command == "approve":
            result = pipe.approve(args.date)
        elif args.command == "reject":
            result = pipe.reject(args.date)
        else:
            result = pipe.watchdog()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - e.g. missing NWS_USER_AGENT; show a clean message
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"\nRESULT: {result.status} ({result.date}) {result.detail}")
    if result.permalink:
        print(f"LINK:   {result.permalink}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
