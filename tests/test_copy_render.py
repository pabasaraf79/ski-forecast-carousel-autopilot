import json
from pathlib import Path

import pytest
from PIL import Image

from conftest import FIXTURE, NOW, FakeResponse, ScriptedSession
from ski_autopilot.copywriter import (CopyGenerationError, CopyValidationError, LLMCopywriter, SlideCopy,
                                      TemplateCopywriter, CarouselCopy, extract_json, ungrounded_numbers,
                                      validate_copy)
from ski_autopilot.facts import build_facts
from ski_autopilot.render import H, MAX_JPEG_BYTES, W, render_carousel
from ski_autopilot.weather import load_fixture


@pytest.fixture(scope="module")
def facts():
    forecast, _ = load_fixture(FIXTURE)
    return build_facts(forecast, NOW, location="Park City", tz_name="America/Denver")


@pytest.fixture
def good(facts):
    return TemplateCopywriter("#parkcity #skiutah").generate(facts).to_dict()


def anthropic_reply(data) -> FakeResponse:
    return FakeResponse(200, {"content": [{"type": "text", "text": data if isinstance(data, str) else json.dumps(data)}]})


def llm(session, **kw):
    return LLMCopywriter(provider="anthropic", api_key="k", model="m", system_prompt="sys", session=session,
                         sleep=lambda s: None, **kw)


# ----------------------------------------------------------------------------- validation
def test_template_copy_is_valid_and_grounded(facts, good):
    copy = TemplateCopywriter().generate(facts)
    assert len(copy.slides) == 8 and copy.source == "template"
    for s in copy.slides:
        assert ungrounded_numbers(f"{s.title} {s.big} {s.body}", facts.to_prompt_text()) == []
    assert good["slides"][0]["big"] == "Powder Sat"


def test_invented_number_is_rejected(facts, good):
    good["slides"][2]["body"] = "Up to 12 in of snow is coming!"
    with pytest.raises(CopyValidationError, match="slide 3.*12"):
        validate_copy(good, facts.to_prompt_text(), "llm")


def test_altered_number_is_rejected(facts, good):
    good["slides"][5]["big"] = "Sat 2.5\""  # the facts say 2.7
    with pytest.raises(CopyValidationError, match="not in the facts"):
        validate_copy(good, facts.to_prompt_text(), "llm")


@pytest.mark.parametrize("mutate,message", [
    (lambda d: d["slides"].pop(), "exactly 8"),
    (lambda d: d["slides"][0].__setitem__("title", "x" * 39), "title is 39"),
    (lambda d: d["slides"][1].__setitem__("big", "y" * 15), "big is 15"),
    (lambda d: d["slides"][3].__setitem__("body", "z" * 151), "body is 151"),
    (lambda d: d.__setitem__("caption", ""), "caption is empty"),
    (lambda d: d.__setitem__("caption", "#a " * 31), "31 hashtags"),
])
def test_shape_and_length_rules(facts, good, mutate, message):
    mutate(good)
    with pytest.raises(CopyValidationError, match=message):
        validate_copy(good, facts.to_prompt_text(), "llm")


def test_extract_json_handles_fences_and_prose():
    assert extract_json('Sure!\n```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(CopyValidationError):
        extract_json("no json here")


# ----------------------------------------------------------------------------- LLM client
def test_llm_retries_with_feedback_until_valid(facts, good):
    bad = json.loads(json.dumps(good))
    bad["slides"][2]["body"] = "Expect 12 in!"
    session = ScriptedSession([anthropic_reply(bad), anthropic_reply(good)])
    copy = llm(session).generate(facts)
    assert copy.source == "llm" and len(session.calls) == 2
    second_messages = session.calls[1][2]["json"]["messages"]
    assert second_messages[-1]["role"] == "user" and "Rejected" in second_messages[-1]["content"]
    assert session.calls[0][2]["headers"]["anthropic-version"] == "2023-06-01"


def test_llm_gives_up_after_three_bad_replies(facts):
    session = ScriptedSession([anthropic_reply("not json")] * 3)
    with pytest.raises(CopyGenerationError, match="after 3 attempts"):
        llm(session).generate(facts)


def test_llm_retries_transient_http(facts, good):
    session = ScriptedSession([FakeResponse(529, {}), anthropic_reply(good)])
    assert llm(session).generate(facts).source == "llm"


def test_openai_provider_parses_chat_completions(facts, good):
    reply = FakeResponse(200, {"choices": [{"message": {"content": json.dumps(good)}}]})
    session = ScriptedSession([reply])
    writer = LLMCopywriter(provider="openai", api_key="k", model="m", system_prompt="sys", session=session)
    assert writer.generate(facts).source == "llm"
    assert session.calls[0][2]["json"]["response_format"] == {"type": "json_object"}


# ----------------------------------------------------------------------------- rendering
def test_render_writes_eight_valid_instagram_jpegs(facts, tmp_path):
    copy = TemplateCopywriter().generate(facts)
    paths = render_carousel(facts, copy, tmp_path)
    assert [p.name for p in paths] == [f"slide_{i}.jpg" for i in range(1, 9)]
    for p in paths:
        with Image.open(p) as im:
            assert im.format == "JPEG" and im.size == (W, H) == (1080, 1350)
        assert p.stat().st_size < MAX_JPEG_BYTES
    assert (tmp_path / "contact_sheet.jpg").exists()


def test_render_is_byte_stable(facts, tmp_path):
    copy = TemplateCopywriter().generate(facts)
    a = render_carousel(facts, copy, tmp_path / "a")[0].read_bytes()
    b = render_carousel(facts, copy, tmp_path / "b")[0].read_bytes()
    assert a == b


def test_render_survives_maximum_length_copy(facts, tmp_path):
    slides = [SlideCopy("T" * 38, "B" * 14, "word " * 29) for _ in range(8)]
    render_carousel(facts, CarouselCopy(slides, "caption"), tmp_path)
