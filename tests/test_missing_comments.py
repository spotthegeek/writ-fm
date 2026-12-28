"""A Reddit post without its comments must not be asked to include some."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from station.content_generator import talk_generator as tg


@pytest.fixture
def build(monkeypatch):
    monkeypatch.setattr(tg, "build_host_prompt", lambda *a, **k: "HOST")
    monkeypatch.setattr(tg, "resolve_word_targets", lambda *a, **k: (500, 900))
    show = SimpleNamespace(
        show_id="s", name="Show", description="", host="nova", topic_focus="", guests=[],
        hosts=[{"id": "nova", "role": "primary"}], segment_types=["reddit_post"], bumper_style="ambient",
    )

    def _build(comments):
        ctx = tg.SourceContext(
            source_type="reddit", source_value="x", title="T", body="body",
            comments=comments, source_material="material",
        )
        return tg.build_generation_prompt(show, "reddit_post", "T", {}, source_context=ctx)

    return _build


def test_without_comments_the_template_stops_asking_for_them(build):
    prompt = build([])
    assert "No comments from this thread are available" in prompt
    assert "Bring in a handful" not in prompt
    assert "Retell the original post" in prompt


def test_with_comments_the_template_is_unchanged(build):
    prompt = build(["- someone: hi"])
    assert "Bring in a handful" in prompt
    assert "No comments from this thread" not in prompt
