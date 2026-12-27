"""Past-years archive behind a dead Reddit feed.

Arctic Shift went down on 2026-12-22 and PullPush, slow and rate-limited, was
asked once or twice per slot, so nosleep and talesfromtechsupport made nothing.
"""

from __future__ import annotations

import json
import urllib.parse
from datetime import datetime

import pytest

from station.content_generator import talk_generator as tg


def _post(post_id: str, year: int, sub: str, selftext: str | None = None) -> dict:
    return {
        "id": post_id,
        "subreddit": sub,
        "permalink": f"/r/{sub}/comments/{post_id}/story/",
        "title": f"Title for {post_id}",
        "selftext": " ".join(["word"] * 400) if selftext is None else selftext,
        "created_utc": datetime(year, 6, 1).timestamp(),
        "num_comments": 5,
        "score": 100,
        "author": "someone",
        "irrelevant": "x",
    }


@pytest.fixture
def pullpush(monkeypatch):
    """Arctic Shift down (conftest's guard); PullPush answers from `state`."""
    monkeypatch.setenv("WRIT_REDDIT_SOURCE", "arctic_shift")
    monkeypatch.setattr(tg.time, "sleep", lambda seconds: None)
    state: dict = {"calls": [], "fail": 0}

    def _fetch(url, timeout=None):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        state["calls"].append((query, timeout))
        if state["fail"]:
            state["fail"] -= 1
            raise RuntimeError("429")
        year = datetime.fromtimestamp(int(query["after"])).year
        sub = query["subreddit"]
        rows = [_post(f"y{year}n{i}", year, sub) for i in range(5)]
        rows.append(_post(f"y{year}gone", year, sub, "[removed]"))
        return json.dumps({"data": rows}).encode()

    monkeypatch.setattr(tg, "_fetch_url", _fetch)
    return state


def _pick(used: set[str], sub: str = "nosleep"):
    ctx = tg._fetch_reddit_subreddit_context_with_strategy(f"/r/{sub}/", 7, "top", used, "reddit_storytelling")
    used.add(tg._canonical_source_key("reddit_thread", ctx.source_value))
    return ctx


def test_one_request_serves_every_slot_without_repeats(pullpush):
    used: set[str] = set()
    titles = {_pick(used).title for _ in range(5)}

    assert len(titles) == 5
    assert not any("gone" in title for title in titles)
    assert len(pullpush["calls"]) == 1
    query, timeout = pullpush["calls"][0]
    assert query["sort_type"] == "score"
    assert timeout == tg.PULLPUSH_ARCHIVE_TIMEOUT_SECONDS


def test_old_post_is_placed_in_time(pullpush):
    assert "it is not current" in _pick(set()).format_instructions


def test_next_job_adds_a_year_to_the_saved_ones(pullpush):
    _pick(set())
    tg._PULLPUSH_ARCHIVE_CACHE.clear()  # a new process
    posts = tg._pullpush_archive_posts("nosleep")

    assert len(pullpush["calls"]) == 2
    assert len({datetime.fromtimestamp(p["created_utc"]).year for p in posts}) == 2
    assert "irrelevant" not in posts[0]


def test_saved_years_survive_pullpush_failing(pullpush):
    _pick(set())
    tg._PULLPUSH_ARCHIVE_CACHE.clear()
    pullpush["fail"] = 99

    assert _pick(set()).title.startswith("Title for y")
    assert len(pullpush["calls"]) == 2  # one try, no retries, with posts in hand


def test_empty_disk_retries_then_stops_asking(pullpush):
    pullpush["fail"] = 2
    assert len(tg._pullpush_archive_posts("nosleep")) == 5
    tg._PULLPUSH_ARCHIVE_CACHE.clear()

    pullpush["fail"] = 99
    before = len(pullpush["calls"])
    assert tg._pullpush_archive_posts("talesfromtechsupport") == []
    assert tg._pullpush_archive_posts("talesfromtechsupport") == []
    assert len(pullpush["calls"]) - before == tg.PULLPUSH_ARCHIVE_ATTEMPTS


def test_topical_subreddits_do_not_use_the_archive(pullpush, monkeypatch):
    monkeypatch.setattr(tg, "_pullpush_archive_posts", lambda sub: pytest.fail("archive used"))
    monkeypatch.setattr(tg, "_pullpush_fetch_subreddit_posts", lambda *a, **k: [_post("recent", 2026, "sysadmin")])

    assert _pick(set(), "sysadmin").title == "Title for recent"


def test_working_feed_never_touches_the_archive(pullpush, monkeypatch):
    fresh = _post("fresh", 2026, "nosleep")
    fresh["created_utc"] = tg.time.time() - 3600
    monkeypatch.setattr(tg, "_arctic_get", lambda path, params: [fresh] if path != "comments/tree" else [])

    assert _pick(set()).title == "Title for fresh"
    assert pullpush["calls"] == []
