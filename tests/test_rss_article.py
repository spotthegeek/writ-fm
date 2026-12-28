"""rss_article: one segment per article from a full-text feed.

sysadmin and alien_theory read only Reddit, whose public API closes in March
2027. rss_feed could not replace it: it digests headlines and is then "used"
as a whole feed for the entire re-air window.
"""

from __future__ import annotations

import time
from email.utils import formatdate
from pathlib import Path

import pytest

from station.content_generator import talk_generator as tg
from station.stream_gapless import _extract_segment_type

FEED = "https://example.org/rss"


def _item(title: str, *, days: float = 1, words: int = 400, tail: str = "") -> str:
    slug = title.lower().replace(" ", "-").replace("'", "").replace(":", "")
    body = "<p>" + " ".join(["word"] * words) + "</p><pre>secretcode</pre>" + tail
    return (
        f"<item><title>{title}</title><link>https://example.org/{slug}</link>"
        f"<pubDate>{formatdate(time.time() - days * 86400)}</pubDate>"
        f"<description>short</description><content:encoded><![CDATA[{body}]]></content:encoded></item>"
    )


@pytest.fixture
def feed(monkeypatch):
    state: dict = {"items": [], "calls": 0}

    def _fetch(url, timeout=None):
        assert url == FEED, "only the feed may be fetched"
        state["calls"] += 1
        return (
            '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
            f"<title>Example Times</title>{''.join(state['items'])}</channel></rss>"
        ).encode()

    monkeypatch.setattr(tg, "_fetch_url", _fetch)
    return state


def _load(used: set[str], lookback: int = 30):
    ctx = tg.load_source_context("rss_article", FEED, lookback_days=lookback, used_source_keys=used)
    if ctx:
        used.add(tg._canonical_source_key(ctx.source_type, ctx.source_value))
    return ctx


def test_each_slot_gets_the_next_unused_article(feed):
    feed["items"] = [_item("Older", days=3), _item("Newer", days=1)]
    used: set[str] = set()

    assert [_load(used).title, _load(used).title, _load(used)] == ["Newer", "Older", None]
    assert feed["calls"] == 1


def test_uses_full_text_and_credits_the_publication(feed):
    feed["items"] = [_item("Story", tail="<p>The post Story appeared first on Example Times.</p>")]
    ctx = _load(set())

    assert len(ctx.body.split()) == 400
    assert "secretcode" not in ctx.body and "appeared first" not in ctx.body
    assert "Credit Example Times by name" in ctx.format_instructions


def test_skips_code_posts_thin_posts_and_old_posts(feed):
    feed["items"] = [
        _item("CodeSOD: Bad Loop"), _item("Error'd: Oops"), _item("Thin", words=50), _item("Ancient", days=60),
    ]
    assert _load(set()) is None


def test_old_article_is_placed_in_time(feed):
    feed["items"] = [_item("Archive", days=60)]
    assert "it is not current" in _load(set(), lookback=90).format_instructions


def test_article_type_is_defined_and_recognised_on_air():
    assert tg._min_source_words_for("article") == 250
    assert _extract_segment_type(Path("article_a_ufo_story_20261228_030000.wav")) == "article"
    assert _extract_segment_type(Path("reddit_post_an_article_20261228_030000.wav")) == "reddit_post"
