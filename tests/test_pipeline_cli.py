import json
import os
from datetime import datetime, timezone

import pytest

from conftest import FIXTURE, NOW, ROOT, FakeGraph, graph_error
from ski_autopilot.__main__ import main
from ski_autopilot.config import Config, ConfigError, load_dotenv
from ski_autopilot.copywriter import CopyGenerationError, TemplateCopywriter
from ski_autopilot.hosting import DryRunHost
from ski_autopilot.instagram import DryRunInstagram, InstagramClient
from ski_autopilot.notify import OutboxNotifier
from ski_autopilot.pipeline import Pipeline
from ski_autopilot.state import State
from ski_autopilot.weather import WeatherError, load_fixture

DAY = "2026-12-02"


def make(tmp_path, *, mode="auto", copywriter=None, weather=None, graph=None, ig=None, **cfg_kw):
    cfg = Config(approval_mode=mode, state_dir=str(tmp_path / "state"), out_dir=str(tmp_path / "out"), **cfg_kw)
    graph = graph or FakeGraph()
    ig = ig or InstagramClient("178414", "TOKEN", session=graph, sleep=lambda s: None)
    notifier = OutboxNotifier(tmp_path / "outbox")
    pipe = Pipeline(
        cfg, weather=weather or (lambda now: load_fixture(FIXTURE)), copywriter=copywriter or TemplateCopywriter(),
        notifier=notifier, host=DryRunHost(), ig=ig, state=State(cfg.state_dir), out_root=tmp_path / "out",
        verify_urls=False,
    )
    return pipe, graph, notifier


# ----------------------------------------------------------------------------- happy path + idempotency
def test_auto_mode_posts_once_and_records_it(tmp_path):
    pipe, graph, notifier = make(tmp_path)
    result = pipe.run(NOW)
    assert result.status == "posted" and result.permalink.endswith("TEST123/")
    assert len(graph.posts("/media_publish")) == 1 and pipe.state.is_posted(DAY)
    assert "Posted" in notifier.sent[-1].subject
    assert len(result.slides) == 8 and (tmp_path / "out" / DAY / "caption.txt").exists()


def test_running_twice_never_double_posts(tmp_path):
    pipe, graph, _ = make(tmp_path)
    pipe.run(NOW)
    calls_after_first = len(graph.calls)
    again = pipe.run(NOW)
    assert again.status == "already_posted" and len(graph.calls) == calls_after_first


def test_dry_run_calls_nothing_and_writes_no_state(tmp_path):
    ig = DryRunInstagram()
    pipe, graph, _ = make(tmp_path, ig=ig)
    result = pipe.run(NOW, dry_run=True)
    assert result.status == "dry_run" and len(ig.calls) == 11 and graph.calls == []
    assert not (tmp_path / "state" / "state.json").exists()


# ----------------------------------------------------------------------------- approval toggle
def test_approve_mode_sends_preview_and_posts_nothing(tmp_path):
    pipe, graph, notifier = make(tmp_path, mode="approve")
    result = pipe.run(NOW)
    assert result.status == "pending_approval" and graph.calls == []
    preview = notifier.sent[0]
    assert "Approve" in preview.subject and f"approve {DAY}" in preview.body
    assert preview.attachments[0].name == "contact_sheet.jpg"
    again = pipe.run(NOW)  # a second scheduler tick must not spam another preview
    assert again.status == "pending_approval" and len(notifier.sent) == 1


def test_approving_publishes_and_clears_the_queue(tmp_path):
    pipe, graph, _ = make(tmp_path, mode="approve")
    pipe.run(NOW)
    result = pipe.approve(DAY)
    assert result.status == "posted" and len(graph.posts("/media_publish")) == 1
    assert pipe.state.get_pending(DAY) is None and pipe.state.is_posted(DAY)
    assert pipe.approve(DAY).status == "failed"  # nothing left to approve


def test_rejecting_discards_the_preview(tmp_path):
    pipe, graph, notifier = make(tmp_path, mode="approve")
    pipe.run(NOW)
    assert pipe.reject(DAY).status == "rejected" and graph.calls == []
    assert pipe.state.get_pending(DAY) is None and "Skipped" in notifier.sent[-1].subject


def test_mode_can_be_switched_per_run(tmp_path):
    pipe, graph, _ = make(tmp_path, mode="approve")
    assert pipe.run(NOW, mode="auto").status == "posted" and len(graph.posts("/media_publish")) == 1


# ----------------------------------------------------------------------------- failures are never silent
def test_weather_outage_alerts_and_posts_nothing(tmp_path):
    def down(now):
        raise WeatherError("NWS down")

    pipe, graph, notifier = make(tmp_path, weather=down)
    result = pipe.run(NOW)
    assert result.status == "failed" and graph.calls == []
    assert "FAILED at weather" in notifier.sent[0].subject and "re-run" in notifier.sent[0].body
    assert not pipe.state.is_posted(DAY)


def test_stale_forecast_is_not_posted(tmp_path):
    pipe, graph, notifier = make(tmp_path)
    result = pipe.run(datetime(2026, 12, 4, 13, tzinfo=timezone.utc))
    assert result.status == "failed" and graph.calls == [] and "FAILED at facts" in notifier.sent[0].subject


def test_expired_token_alerts_with_the_fix(tmp_path):
    graph = FakeGraph()
    graph.fail_next.append(("/media", graph_error(190, "Session has expired")))
    pipe, _, notifier = make(tmp_path, graph=graph)
    assert pipe.run(NOW).status == "failed"
    assert "FAILED at publish" in notifier.sent[0].subject and "token" in notifier.sent[0].body
    assert not pipe.state.is_posted(DAY)
    assert pipe.run(NOW).status == "posted"  # after the token is fixed, the same day can still go out


def test_ai_failure_falls_back_to_template_with_a_warning(tmp_path):
    class BrokenLLM:
        def generate(self, facts):
            raise CopyGenerationError("model rejected 3 times")

    pipe, graph, notifier = make(tmp_path, copywriter=BrokenLLM())
    assert pipe.run(NOW).status == "posted"
    assert any("WARNING" in m.subject for m in notifier.sent)
    assert json.loads((tmp_path / "out" / DAY / "copy.json").read_text())["source"] == "template"


def test_fallback_can_be_disabled(tmp_path):
    class BrokenLLM:
        def generate(self, facts):
            raise CopyGenerationError("nope")

    pipe, graph, notifier = make(tmp_path, copywriter=BrokenLLM(), copy_fallback=False)
    assert pipe.run(NOW).status == "failed" and graph.calls == [] and "FAILED at copy" in notifier.sent[0].subject


# ----------------------------------------------------------------------------- crash recovery
def test_crash_between_container_and_publish_resumes_without_rebuilding(tmp_path):
    pipe, graph, _ = make(tmp_path)
    pipe.state.set_inflight(DAY, "c99")
    graph.status_script["c99"] = ["FINISHED"]
    assert pipe.run(NOW).status == "posted"
    assert graph.posts("/media") == [] and len(graph.posts("/media_publish")) == 1  # reused c99


def test_crash_after_publish_does_not_post_twice(tmp_path):
    pipe, graph, _ = make(tmp_path)
    pipe.state.set_inflight(DAY, "c99")
    graph.status_script["c99"] = ["PUBLISHED"]
    result = pipe.run(NOW)
    assert result.status == "posted" and "already live" in result.detail
    assert graph.posts("/media_publish") == [] and pipe.state.is_posted(DAY)


def test_expired_container_is_rebuilt(tmp_path):
    pipe, graph, _ = make(tmp_path)
    pipe.state.set_inflight(DAY, "c99")
    graph.status_script["c99"] = ["EXPIRED"]
    assert pipe.run(NOW).status == "posted" and len(graph.posts("/media")) == 9


# ----------------------------------------------------------------------------- watchdog
def test_watchdog_stays_quiet_before_the_deadline(tmp_path):
    pipe, _, notifier = make(tmp_path)
    assert pipe.watchdog(NOW).status == "ok" and notifier.sent == []  # 06:00 Mountain < 07:00


def test_watchdog_alerts_when_nothing_happened(tmp_path):
    pipe, _, notifier = make(tmp_path)
    late = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)  # 08:00 Mountain
    assert pipe.watchdog(late).status == "missed" and "NOTHING POSTED" in notifier.sent[0].subject


def test_watchdog_is_happy_after_a_post(tmp_path):
    pipe, _, notifier = make(tmp_path)
    pipe.run(NOW)
    sent_before = len(notifier.sent)
    assert pipe.watchdog(datetime(2026, 12, 2, 15, tzinfo=timezone.utc)).status == "ok"
    assert len(notifier.sent) == sent_before


def test_watchdog_nags_about_an_unapproved_preview(tmp_path):
    pipe, _, notifier = make(tmp_path, mode="approve")
    pipe.run(NOW)
    assert pipe.watchdog(datetime(2026, 12, 2, 15, tzinfo=timezone.utc)).status == "pending_approval"
    assert "Waiting for your approval" in notifier.sent[-1].subject


# ----------------------------------------------------------------------------- config + CLI
def test_config_validation_and_required_settings():
    with pytest.raises(ConfigError, match="APPROVAL_MODE"):
        Config(approval_mode="maybe").validate()
    with pytest.raises(ConfigError, match="IG_ACCESS_TOKEN.*S3_BUCKET"):
        Config(ig_user_id="1").require_live_publish()


def test_env_example_loads_into_a_valid_config(monkeypatch):
    """Regression: the shipped example must work when copied to .env (no inline comments swallowed into values)."""
    monkeypatch.setattr(os, "environ", {})
    load_dotenv(ROOT / ".env.example")
    cfg = Config.from_env()
    cfg.validate()
    assert (cfg.approval_mode, cfg.powder_min_in, cfg.max_forecast_age_hours, cfg.post_by) == ("approve", 2.0, 24.0, "07:00")
    assert cfg.hashtags.startswith("#parkcity ") and cfg.hashtags.endswith("#powder") and cfg.copy_fallback is True


def test_cli_dry_run_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))
    code = main(["run", "--dry-run", "--fixture", str(FIXTURE), "--now", "2026-12-02T13:00:00Z",
                 "--out", str(tmp_path / "out")])
    assert code == 0 and "RESULT: dry_run" in capsys.readouterr().out
    assert len(list((tmp_path / "out" / DAY).glob("slide_*.jpg"))) == 8


def test_cli_live_run_without_settings_exits_with_a_clear_error(tmp_path, monkeypatch, capsys):
    for var in ("NWS_USER_AGENT", "IG_USER_ID", "IG_ACCESS_TOKEN", "SMTP_HOST", "WEBHOOK_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))
    assert main(["run"]) == 2
    assert "User-Agent" in capsys.readouterr().err
