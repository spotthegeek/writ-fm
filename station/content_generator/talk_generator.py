#!/usr/bin/env python3
"""
WRIT-FM Talk Segment Generator

Generates long-form talk show content for the talk-first radio format.
Uses Claude CLI for scripts and Kokoro TTS for rendering.

Segment types:
  Long-form (primary content, 1500-3000 words):
    deep_dive       - Extended single-topic exploration
    news_analysis   - Current events through late-night lens (uses RSS headlines)
    interview       - Simulated interview with historical/fictional figure
    panel           - Two hosts discuss topic from different angles
    story           - Narrative storytelling, true stories from music/culture
    listener_mailbag - Invented listener letters + responses
    music_essay     - Extended essay on artist/album/genre

  Short-form (transitions):
    station_id      - 15-30 word station identification
    show_intro      - 80-150 word show opening
    show_outro      - 60-120 word show closing

Usage:
    uv run python talk_generator.py                                # Current show
    uv run python talk_generator.py --show midnight_signal --count 5
    uv run python talk_generator.py --type deep_dive --topic "why vinyl matters"
    uv run python talk_generator.py --all --count 3                # 3 per show
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
import re
import urllib.parse
import urllib.request
import urllib.error

import yaml

from station.content_generator.helpers import log, preprocess_for_tts, fetch_headlines, format_headlines, run_claude, make_short_title

warnings.filterwarnings(
    "ignore",
    message=r"dropout option adds dropout after all but last recurrent layer.*",
    category=UserWarning,
)
warnings.filterwarnings(
    "ignore",
    message=r"`torch\.nn\.utils\.weight_norm` is deprecated.*",
    category=FutureWarning,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEDULE_PATH = PROJECT_ROOT / "config"
SEGMENT_TYPES_PATH = PROJECT_ROOT / "config" / "segment_types.yaml"
OUTPUT_DIR = PROJECT_ROOT / "output" / "talk_segments"
SCRIPTS_DIR = PROJECT_ROOT / "output" / "scripts"
STATE_DIR = PROJECT_ROOT / "output" / "state"
SOURCE_CACHE_DIR = PROJECT_ROOT / "output" / "source_cache"
YOUTUBE_CACHE_DIR = SOURCE_CACHE_DIR / "youtube"

from station.schedule import load_schedule, StationSchedule
from station.time_utils import station_now, station_iso_now
from station.content_generator.persona import HOSTS, get_host, build_host_prompt, resolve_station_name
from shared.hosts import (
    assignment_voice as shared_assignment_voice,
    assignment_wpm as shared_assignment_wpm,
    host_label as shared_host_label,
    primary_host_assignment as shared_primary_host_assignment,
    secondary_host_assignment as shared_secondary_host_assignment,
)
from shared.settings import MAC_TTS_BACKENDS, default_tts_backend, default_voice_for_backend, tts_fallback_backend

# =============================================================================
# SEGMENT TYPE DEFINITIONS
# =============================================================================

DEFAULT_SEGMENT_TYPES = {
    "deep_dive": {
        "name": "Deep Dive",
        "word_count_min": 1500,
        "word_count_max": 2500,
        "multi_voice": False,
        "prompt_template": """Write an extended exploration of this topic. Go deep.
Build your central idea through stories, examples, tangents.
Let one thought lead naturally to another. Circle back to earlier threads.
Include specific details: years, names, places when relevant.
Structure: open with a hook, develop through 3-4 connected ideas, land somewhere unexpected.
Use [pause] for natural rhythm. Output ONLY the spoken words.""",
    },
    "news_analysis": {
        "name": "News Analysis",
        "word_count_min": 1500,
        "word_count_max": 2000,
        "multi_voice": False,
        "prompt_template": """Analyze these headlines through a late-night lens.
Don't just report - interpret. What patterns do you see? What's being missed?
Connect current events to deeper themes. Ask the questions daytime anchors don't.
Be thoughtful, not reactive. Skeptical but not cynical.

HEADLINES:
{headlines}

Use [pause] for natural rhythm. Output ONLY the spoken words.""",
    },
    "interview": {
        "name": "Interview",
        "word_count_min": 2000,
        "word_count_max": 3000,
        "multi_voice": True,
        "prompt_template": """Write a simulated interview where {primary_host_name} talks with {guest_name}.
Format with HOST: and GUEST: markers on separate lines.
The guest is a fictional/composite character, not a real living person being impersonated.
The conversation should feel natural - interruptions, tangents, moments of surprise.
Build to genuine insight or revelation.
Use [pause] for natural rhythm. Output ONLY the spoken dialogue.""",
    },
    "panel": {
        "name": "Panel",
        "word_count_min": 2000,
        "word_count_max": 3000,
        "multi_voice": True,
        "prompt_template": """Write a discussion between {primary_host_name} and {secondary_host_name} on this topic.
Format with HOST_A: and HOST_B: markers on separate lines.
They have different perspectives but mutual respect.
The conversation should build - start with disagreement, find nuance, reach unexpected common ground.
Include moments of genuine surprise and humor.
Use [pause] for natural rhythm. Output ONLY the spoken dialogue.""",
    },
    "story": {
        "name": "Story",
        "word_count_min": 1500,
        "word_count_max": 2500,
        "multi_voice": False,
        "prompt_template": """Tell a story. It can be true, apocryphal, or mythological - but tell it like it happened.
Good stories have specific details: the color of the room, the year, the weather.
Build tension. Let the listener wonder where this is going.
The ending should reframe everything that came before.
Use [pause] for dramatic effect. Output ONLY the spoken words.""",
    },
    "reddit_storytelling": {
        "name": "Reddit Storytelling",
        "word_count_min": 1200,
        "word_count_max": 2200,
        "multi_voice": False,
        "prompt_template": """Read the Reddit post as a story, not a summary.
Stay close to the original wording and arc. Do not add commentary or analysis.
Use light performance cues sparingly where they fit the story: [pause], [sigh], [laugh], [chuckle].
If the post is already a story, preserve its pacing and tone.
Do not discuss comments, external links, or your own reaction.
Output ONLY the spoken words.""",
    },
    "reddit_post": {
        "name": "Reddit Post",
        "word_count_min": 1400,
        "word_count_max": 2200,
        "multi_voice": False,
        "prompt_template": """Turn this Reddit thread into a compelling on-air segment.
Open by grounding the listener in the subreddit and what kind of post this is.
Retell the original post clearly and vividly in radio-friendly language.
Bring in a handful of revealing, funny, skeptical, or emotionally resonant comments.
If the post links to outside material, weave in the useful parts without sounding like you're reading a webpage.
Distinguish between the original post, the community reaction, and the host's own interpretation.
Output ONLY the spoken words.""",
    },
    "youtube": {
        "name": "YouTube",
        "word_count_min": 1400,
        "word_count_max": 2400,
        "multi_voice": False,
        "prompt_template": """Turn this YouTube video into a compelling on-air segment.
Ground the listener in the channel, the title, and what kind of video this is.
Use the transcript, audio-derived notes, and metadata as your primary source material.
Summarize the key beats, arguments, or story clearly and vividly.
If there is no usable transcript, work from the title, description, chapters, and metadata.
Keep the narration radio-friendly. Output ONLY the spoken words.""",
    },
    "listener_mailbag": {
        "name": "Listener Mailbag",
        "word_count_min": 1500,
        "word_count_max": 2000,
        "multi_voice": False,
        "prompt_template": """Write a segment responding to invented listener messages.
Create 2-3 messages from listeners (with first names and cities).
Each message should touch on something real - a memory, a question, a feeling.
Respond to each with genuine warmth and thoughtfulness.
Format: read the message, then respond. Natural transitions between letters.
Use [pause] for natural rhythm. Output ONLY the spoken words.""",
    },
    "music_essay": {
        "name": "Music Essay",
        "word_count_min": 1500,
        "word_count_max": 2500,
        "multi_voice": False,
        "prompt_template": """Write an extended essay about music.
This is not a review. It's a love letter, an excavation, a meditation.
Pick a specific angle: a single song, a studio, a year, a collaboration, a genre's birth.
Use vivid, sensory language. Make the listener hear what you're describing.
Be specific with details but universal with feeling.
Use [pause] for natural rhythm. Output ONLY the spoken words.""",
    },
    "station_id": {
        "name": "Station ID",
        "word_count_min": 15,
        "word_count_max": 30,
        "multi_voice": False,
        "prompt_template": """Write a short, direct station ID for {show_name} on {station_name}.
Use one sentence. Be plain and on-air, not poetic.
Mention the show name and station name if it fits naturally.
Do not invent imagery or a backstory.
Output ONLY the spoken text. No quotes, headers, or explanations.""",
    },
    "show_intro": {
        "name": "Show Intro",
        "word_count_min": 80,
        "word_count_max": 150,
        "multi_voice": False,
        "prompt_template": """Write an 80-150 word opening for the show.
Welcome listeners. Set the mood. Hint at what's ahead without being specific.
Ground the listener in time and space - what hour is it, what kind of night.
Output ONLY the spoken text.""",
    },
    "show_outro": {
        "name": "Show Outro",
        "word_count_min": 60,
        "word_count_max": 120,
        "multi_voice": False,
        "prompt_template": """Write a 60-120 word show closing.
Thank the listener for staying. Acknowledge the time spent together.
Hint at what's next on the station. Leave them with something to carry.
Output ONLY the spoken text.""",
    },
}


def load_segment_type_definitions() -> dict[str, dict]:
    data: dict[str, dict] = {}
    if SEGMENT_TYPES_PATH.exists():
        try:
            payload = yaml.safe_load(SEGMENT_TYPES_PATH.read_text()) or {}
            data = payload.get("segment_types", {}) or {}
        except Exception as exc:
            log(f"Failed to load segment_types.yaml: {exc}")
    merged = {key: dict(value) for key, value in DEFAULT_SEGMENT_TYPES.items()}
    for sid, cfg in data.items():
        if sid in merged:
            merged[sid] = {**merged[sid], **(cfg or {})}
        else:
            merged[sid] = cfg or {}
    return merged


SEGMENT_DEFINITIONS = load_segment_type_definitions()


def get_segment_type_definition(segment_type: str) -> dict:
    return SEGMENT_DEFINITIONS.get(segment_type, DEFAULT_SEGMENT_TYPES["deep_dive"])


def segment_word_targets(segment_type: str) -> tuple[int, int]:
    cfg = get_segment_type_definition(segment_type)
    return int(cfg.get("word_count_min", 1500)), int(cfg.get("word_count_max", 2500))


# --- runtime-based targets -------------------------------------------------
# A segment type may declare its length as runtime minutes instead of raw word
# counts. Words are then derived from the WPM of the hosts who actually speak it,
# so "5 minutes" means 5 minutes whether the host talks at 110 or 145 wpm.
# Types that declare neither keep their legacy word_count_min/max untouched.

_DEFAULT_SOURCE_WORDS_MIN = 250
_DEFAULT_SOURCE_WORDS_MAX = 2500


def _source_size_words(source_context, count_comments: bool = True) -> int:
    """Rough size of the usable material for a segment.

    Comments are excluded for types that ignore them (storytelling reads the post
    only), so both the size gate and the runtime scaling see the same material the
    script will actually be built from.
    """
    if source_context is None:
        return 0
    body = getattr(source_context, "body", "") or ""
    n = len(body.split())
    if count_comments:
        comments = getattr(source_context, "comments", None) or []
        n += sum(len(str(c).split()) for c in comments)
    if n:
        return n
    # Fall back to whatever was assembled for the prompt
    return len((getattr(source_context, "source_material", "") or "").split())


_COMMENT_WORD_ALLOWANCE = 15   # rough usable words contributed per comment


def _min_source_words_for(segment_type: str) -> int:
    """Smallest source a segment type can work with, 0 when it does not care."""
    if not segment_type:
        return 0
    cfg = get_segment_type_definition(segment_type)
    try:
        return max(0, int(cfg.get("min_source_words", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _segment_counts_comments(segment_type: str) -> bool:
    if not segment_type:
        return False
    return bool(get_segment_type_definition(segment_type).get("source_counts_comments"))


def _listing_post_source_words(data: dict, count_comments: bool = False) -> int:
    """Approximate usable material in a raw Reddit listing post.

    Used to skip posts too small to fill the segment's minimum runtime before
    paying for a full thread fetch.
    """
    body = _clean_text_block(data.get("selftext") or "")
    words = len(body.split())
    if count_comments:
        try:
            n_comments = int(data.get("num_comments") or 0)
        except (TypeError, ValueError):
            n_comments = 0
        # Count only the comments a thread fetch keeps (REDDIT_COMMENT_LIMIT). Crediting
        # up to 40 made busy link posts look big, then fail the real size gate after the
        # fetch: r/sysadmin's top posts were rejected four in a row on 2026-10-19.
        words += min(n_comments, REDDIT_COMMENT_LIMIT) * _COMMENT_WORD_ALLOWANCE
    return words


def _source_size_fraction(source_context, cfg: dict) -> float:
    """Map source size onto 0.0-1.0 across the configured span."""
    words = _source_size_words(source_context, bool(cfg.get("source_counts_comments", True)))
    lo = int(cfg.get("source_words_min", _DEFAULT_SOURCE_WORDS_MIN))
    hi = int(cfg.get("source_words_max", _DEFAULT_SOURCE_WORDS_MAX))
    if hi <= lo:
        return 0.0
    return min(1.0, max(0.0, (words - lo) / (hi - lo)))


def segment_effective_wpm(show, segment_type: str, backend: str = "kokoro") -> float:
    """Average speaking pace of the hosts who will actually voice this segment."""
    primary = _primary_host_assignment(show)
    rates = [float(_pace_wpm_for_assignment(primary, backend))]
    if _uses_secondary_host_dialogue(show, segment_type):
        secondary = _secondary_host_assignment(show, primary)
        if secondary:
            rates.append(float(_pace_wpm_for_assignment(secondary, backend)))
    return sum(rates) / len(rates)


def resolve_word_targets(
    segment_type: str,
    show=None,
    source_context=None,
    backend: str = "kokoro",
) -> tuple[int, int]:
    """Word band for a segment, derived from runtime minutes where declared.

    For source-scaled types the target runtime slides between the configured
    minimum and maximum according to how much source material there is, so a
    short Reddit post produces a short read and a long thread a long one.
    """
    cfg = get_segment_type_definition(segment_type)
    rt_min = cfg.get("runtime_minutes_min")
    rt_max = cfg.get("runtime_minutes_max")
    if rt_min is None or rt_max is None:
        return segment_word_targets(segment_type)

    rt_min = float(rt_min)
    rt_max = float(rt_max)
    wpm = segment_effective_wpm(show, segment_type, backend) if show is not None else 130.0

    if cfg.get("scale_with_source") and source_context is not None:
        target = rt_min + (rt_max - rt_min) * _source_size_fraction(source_context, cfg)
        # Band around the scaled target, clamped so it never escapes the
        # declared runtime range in either direction. Deliberately loose: the band
        # drives the repair/condense gates, and normal variation in how much a
        # model expands a given post should not trip them.
        lo_min = max(rt_min, target * 0.85)
        hi_min = min(rt_max, target * 1.25)
        if hi_min <= lo_min:
            hi_min = min(rt_max, lo_min * 1.1)
    else:
        lo_min, hi_min = rt_min, rt_max

    min_words = max(1, int(round(lo_min * wpm)))
    max_words = max(min_words + 1, int(round(hi_min * wpm)))
    return min_words, max_words

# =============================================================================
# TOPIC POOLS
# =============================================================================

TOPIC_POOLS = {
    "philosophy": [
        "The 3am mind - why we think differently in darkness",
        "Alone together - the paradox of mass media intimacy",
        "The archaeology of memory - how songs excavate the past",
        "Waiting rooms of the soul - the liminal spaces we inhabit",
        "The democracy of insomnia - who else is awake right now",
        "Time as texture - why some hours feel longer than others",
        "The comfort of routine - rituals that hold us together",
        "Nostalgia as navigation - using the past to find the future",
        "The weight of small things - objects that carry meaning",
        "Silence as sound - what we hear when nothing plays",
        "The myth of productivity - what we lose when everything must be useful",
        "Boredom as portal - what happens when we stop filling every moment",
        "The loneliness of crowds versus the company of solitude",
        "Why we tell stories to strangers in the dark",
        "The philosophy of night shifts - what the invisible economy teaches us",
    ],
    "music_history": [
        "The secret history of the B-side - when the throwaway becomes the classic",
        "How geography shaped sound - the cities that invented genres",
        "The lost art of the album sequence - why track order matters",
        "Recording studios as instruments - rooms that shaped decades of music",
        "The sample and the sampled - how old records live in new ones",
        "One-hit wonders who deserved more - careers that should have been",
        "The technology of music - from wax cylinders to streaming algorithms",
        "Regional scenes that never crossed over - local sounds lost to time",
        "Pirate radio - outlaws of the airwaves and the sounds they set free",
        "The golden age of the record shop - archaeology for the ears",
        "How jazz escaped from New Orleans and conquered the world",
        "The birth of electronic music - when machines learned to feel",
        "Ethiopian jazz and the sound of a country's golden age",
        "The DJ as curator - the art of selection and sequence",
        "Vinyl mastering - the physics of grooves and the art of the cut",
    ],
    "current_events": [
        "What the headlines aren't telling you this week",
        "The economy of attention - who benefits when we're distracted",
        "Technology and trust - the crisis nobody's naming",
        "The changing shape of cities after midnight",
        "Climate reports and the language of urgency",
        "The state of journalism at the end of the world",
        "Immigration stories that don't fit the narrative",
        "The education system as a mirror of what we value",
        "Healthcare access and the geography of survival",
        "The gig economy and the myth of freedom",
    ],
    "culture": [
        "The coffee shop as third place - where strangers become regulars",
        "Night shift workers - the invisible economy that keeps everything running",
        "The last video stores - temples to a dying format",
        "Diners at 2am - confessionals with unlimited refills",
        "24-hour establishments - who keeps the lights on and why",
        "The changing meaning of downtown after dark",
        "Bookstores as sanctuaries - the quiet resistance of print",
        "The art of the mix tape - playlists as unsent letters",
        "Street food and the democracy of flavor",
        "Public transportation at night - the bus as equalizer",
    ],
    "soul_music": [
        "What makes a song 'soul' - it's not a genre, it's an approach",
        "The Muscle Shoals sound and the white musicians who played Black",
        "Motown's assembly line of heartbreak",
        "The gospel roots that feed every groove",
        "Curtis Mayfield and the politics of the bassline",
        "Neo-soul and the question of authenticity",
        "The art of the slow jam - why vulnerability needs a groove",
        "Funk as philosophy - Parliament and the mothership connection",
        "Erykah Badu and the church of vibe",
        "Disco's death and resurrection - who killed the dance floor and who brought it back",
    ],
    "night_philosophy": [
        "What the dark knows that the light doesn't",
        "Sleep as surrender - why we resist the thing we need most",
        "Dreams as the radio station of the subconscious",
        "The 4am confession - why truth comes easier in darkness",
        "Nocturnal animals and what they teach us about seeing differently",
        "The history of the night - how humans learned to occupy the dark",
        "Insomnia as unwanted clarity",
        "The night sky before light pollution - what we lost when we lit up the world",
        "Lullabies and the ancient technology of singing someone to sleep",
        "Why creativity peaks after midnight",
    ],
    "listeners": [
        "Letters from the frequency - your messages answered",
        "The songs that changed your lives - listener stories",
        "Questions from the dark - what you've always wanted to know",
        "Dedications and confessions from the inbox",
        "Where are you listening from? - the geography of our audience",
    ],
}

# Guest characters for interview segments
INTERVIEW_GUESTS = [
    {"name": "a retired record store owner from Detroit", "context": "Spent 40 years curating vinyl for a neighborhood"},
    {"name": "a sound engineer who worked on legendary sessions", "context": "Was in the room when history was made on tape"},
    {"name": "a radio historian", "context": "Studies the golden age of pirate and community radio"},
    {"name": "a jazz archivist from a university collection", "context": "Cataloging a century of forgotten recordings"},
    {"name": "a night shift nurse who listens to us every night", "context": "Knows the hospital's secret soundtrack"},
    {"name": "a former musician who chose to listen instead of play", "context": "Understanding music differently from the audience"},
    {"name": "a street food vendor who works the late shift", "context": "The city's midnight economy and its soundtrack"},
    {"name": "a librarian who specializes in sound recordings", "context": "Preserving voices that time is trying to erase"},
]

REDDIT_USER_AGENT = os.environ.get(
    "WRIT_REDDIT_USER_AGENT",
    "WRIT-FM/1.0 (contact: admin@writ.fm)"
)
REDDIT_TIMEOUT_SECONDS = int(os.environ.get("WRIT_REDDIT_TIMEOUT", "10"))
REDDIT_COMMENT_LIMIT = int(os.environ.get("WRIT_REDDIT_COMMENT_LIMIT", "6"))
# The fetch window used to be a single 25-post listing page while the dedupe
# window was forever, so a slow subreddit emptied within weeks. Reddit caps a
# listing page at 100; paging past that reaches ~400 posts before giving up.
REDDIT_LISTING_PAGE_SIZE = int(os.environ.get("WRIT_REDDIT_LISTING_PAGE_SIZE", "100"))
REDDIT_MAX_LISTING_PAGES = int(os.environ.get("WRIT_REDDIT_MAX_PAGES", "4"))
# How deep into a YouTube channel/playlist to look. The old 12 was smaller than
# a week of uploads on an active channel and smaller than nothing on a quiet one.
YOUTUBE_COLLECTION_DEPTH = int(os.environ.get("WRIT_YOUTUBE_COLLECTION_DEPTH", "50"))
REDDIT_CLIENT_ID = os.environ.get("REDDIT_CLIENT_ID", "")
REDDIT_CLIENT_SECRET = os.environ.get("REDDIT_CLIENT_SECRET", "")
REDDIT_USERNAME = os.environ.get("REDDIT_USERNAME", "")
REDDIT_PASSWORD = os.environ.get("REDDIT_PASSWORD", "")

_REDDIT_TOKEN_CACHE: dict = {"token": None, "expires_at": 0.0}
REDDIT_STORY_SUBREDDITS = {
    "nosleep",
    "prorevenge",
    "writingprompts",
    "writingprompt",
    "shortscarystories",
    "tifu",
    "amitheasshole",
    "offmychest",
    "pettyrevenge",
}


@dataclass
class SourceContext:
    source_type: str
    source_value: str
    title: str = ""
    topic: str = ""
    body: str = ""
    transcript: str = ""
    comments: list[str] = field(default_factory=list)
    source_material: str = ""
    format_instructions: str = ""
    subreddit: str = ""
    story_mode: bool = False
    channel: str = ""
    duration_seconds: float | None = None
    audio_path: str = ""
    transcript_source: str = ""
    source_created_utc: float | None = None


# =============================================================================
# CORE GENERATION
# =============================================================================


def select_topic(topic_focus: str, segment_type: str) -> str:
    """Pick a topic from the pool matching the show's focus."""
    pool = TOPIC_POOLS.get(topic_focus, [])
    if not pool:
        # Fall back to a combined pool
        all_topics = []
        for topics in TOPIC_POOLS.values():
            all_topics.extend(topics)
        pool = all_topics
    return random.choice(pool)


def _fetch_url(url: str, timeout: int = REDDIT_TIMEOUT_SECONDS) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": REDDIT_USER_AGENT,
            "Accept": "application/json,text/html,application/xhtml+xml",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


def _get_reddit_oauth_token() -> str | None:
    """Get a Reddit OAuth bearer token via client_credentials grant.
    Returns None if REDDIT_CLIENT_ID/SECRET are not configured."""
    if not (REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET):
        return None
    now = time.time()
    if _REDDIT_TOKEN_CACHE["token"] and now < _REDDIT_TOKEN_CACHE["expires_at"] - 60:
        return _REDDIT_TOKEN_CACHE["token"]
    try:
        import base64
        credentials = base64.b64encode(
            f"{REDDIT_CLIENT_ID}:{REDDIT_CLIENT_SECRET}".encode()
        ).decode()
        body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
        req = urllib.request.Request(
            "https://www.reddit.com/api/v1/access_token",
            data=body,
            headers={
                "Authorization": f"Basic {credentials}",
                "User-Agent": REDDIT_USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read().decode())
        token = result.get("access_token")
        if token:
            _REDDIT_TOKEN_CACHE["token"] = token
            _REDDIT_TOKEN_CACHE["expires_at"] = now + int(result.get("expires_in", 86400))
            log(f"  Reddit OAuth: token acquired (expires in {result.get('expires_in', 86400)}s)")
            return token
        log(f"  Reddit OAuth: no token in response: {result}")
    except Exception as exc:
        log(f"  Reddit OAuth token fetch failed: {exc}")
    return None


def _fetch_url_reddit(url: str, timeout: int = REDDIT_TIMEOUT_SECONDS) -> bytes:
    """Fetch a Reddit URL. Uses OAuth (oauth.reddit.com) when credentials are configured,
    otherwise falls back to the public API."""
    token = _get_reddit_oauth_token()
    if token:
        # OAuth requests must go to oauth.reddit.com
        url = re.sub(
            r"https?://(?:old\.|www\.)?reddit\.com",
            "https://oauth.reddit.com",
            url,
        )
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": REDDIT_USER_AGENT,
            },
        )
    else:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": REDDIT_USER_AGENT,
                "Accept": "application/json,text/html,application/xhtml+xml",
            },
        )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


def _reddit_allow_nsfw() -> bool:
    """True when OAuth credentials are configured — user has opted in to NSFW content.
    WRIT_REDDIT_ALLOW_NSFW=1 opts in without them, for when Arctic Shift is the
    only source and the Reddit credentials are retired."""
    if os.environ.get("WRIT_REDDIT_ALLOW_NSFW", "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    return bool(REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET)


def _reddit_listing_base() -> str:
    return os.environ.get("WRIT_REDDIT_LISTING_BASE", "https://old.reddit.com").rstrip("/")


def _reddit_thread_base() -> str:
    return os.environ.get("WRIT_REDDIT_THREAD_BASE", "https://www.reddit.com").rstrip("/")


def _pullpush_base() -> str:
    return os.environ.get("WRIT_REDDIT_PULLPUSH_BASE", "https://api.pullpush.io").rstrip("/")


# --- Arctic Shift ------------------------------------------------------------
# Reddit closed self-service API access in November 2025, stopped taking new
# requests on 2026-10-31, and returns 403 "Blocked" to app-only tokens and
# anonymous JSON alike; public API access ends in March 2027. Arctic Shift is a
# volunteer-run copy of Reddit with a free, keyless API that serves the same
# post and comment objects. Its catch: it re-reads each post about a day after
# first seeing it, so posts under ~24 h old mostly show score 1.
#
# WRIT_REDDIT_SOURCE=arctic_shift reads everything from it and never touches
# Reddit. The default, "reddit", keeps the Reddit API first and uses Arctic
# Shift as the first fallback when Reddit refuses (PullPush stays behind it).

ARCTIC_SHIFT_TIMEOUT_SECONDS = int(os.environ.get("WRIT_ARCTIC_SHIFT_TIMEOUT", "30"))
ARCTIC_SHIFT_PAGE_SIZE = 100  # the API's maximum per request
ARCTIC_SHIFT_MAX_PAGES = int(os.environ.get("WRIT_ARCTIC_SHIFT_MAX_PAGES", "6"))
_ARCTIC_POSTS_CACHE: dict[tuple, list[dict]] = {}


def _reddit_source_mode() -> str:
    mode = os.environ.get("WRIT_REDDIT_SOURCE", "reddit").strip().lower().replace("-", "_")
    return "arctic_shift" if mode in {"arctic_shift", "arctic", "arcticshift"} else "reddit"


def _arctic_base() -> str:
    return os.environ.get(
        "WRIT_REDDIT_ARCTIC_BASE", "https://arctic-shift.photon-reddit.com"
    ).rstrip("/")


_ARCTIC_RETRY_DELAYS = (2.0, 6.0)  # seconds; Arctic Shift sheds load with 422/429


def _arctic_get(path: str, params: dict) -> list:
    """GET an Arctic Shift API path and return its `data` list.

    A busy Arctic Shift answers 422 or 429 (first seen live on 2026-11-21 on a
    paged r/sysadmin query that succeeded seconds later), so those and 5xx are
    retried with a short backoff before giving up."""
    url = f"{_arctic_base()}/api/{path.lstrip('/')}?{urllib.parse.urlencode(params)}"
    for attempt in range(len(_ARCTIC_RETRY_DELAYS) + 1):
        try:
            raw = _fetch_url(url, timeout=ARCTIC_SHIFT_TIMEOUT_SECONDS)
            break
        except urllib.error.HTTPError as exc:
            retryable = exc.code in (422, 429) or exc.code >= 500
            if not retryable or attempt >= len(_ARCTIC_RETRY_DELAYS):
                raise
            delay = _ARCTIC_RETRY_DELAYS[attempt]
            log(f"  Arctic Shift {path} answered {exc.code}; retrying in {delay:.0f}s")
            time.sleep(delay)
    payload = json.loads(raw.decode("utf-8", errors="ignore"))
    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(f"Arctic Shift error for {path}: {payload.get('error')}")
    data = payload.get("data") if isinstance(payload, dict) else None
    return data if isinstance(data, list) else []


def _arctic_fetch_posts(
    subreddit: str,
    *,
    after: float = 0.0,
    before: float = 0.0,
    max_pages: int | None = None,
) -> list[dict]:
    """Newest-first posts in r/subreddit created in (after, before), paging back
    in time up to max_pages. Cached for the life of the process, keyed to the
    hour, because one generation job asks for the same listing once per slot."""
    pages = max(1, max_pages or ARCTIC_SHIFT_MAX_PAGES)
    key = (subreddit.lower(), int(after) // 3600, int(before) // 3600, pages)
    if key in _ARCTIC_POSTS_CACHE:
        return _ARCTIC_POSTS_CACHE[key]
    posts: list[dict] = []
    seen: set[str] = set()
    cursor = before
    for _ in range(pages):
        params: dict = {"subreddit": subreddit, "limit": ARCTIC_SHIFT_PAGE_SIZE, "sort": "desc"}
        if after:
            params["after"] = str(int(after))
        if cursor:
            params["before"] = str(int(cursor))
        try:
            page = [p for p in _arctic_get("posts/search", params) if isinstance(p, dict)]
        except Exception as exc:
            if not posts:
                raise
            # A later page failing still leaves a usable listing.
            log(f"  Arctic Shift stopped after {len(posts)} r/{subreddit} post(s): {exc}")
            break
        fresh = [p for p in page if str(p.get("id") or "") not in seen]
        for post in fresh:
            seen.add(str(post.get("id") or ""))
        posts.extend(fresh)
        if len(page) < ARCTIC_SHIFT_PAGE_SIZE or not fresh:
            break
        oldest = min(float(p.get("created_utc") or 0) for p in page)
        if not oldest or (cursor and oldest >= cursor):
            break
        cursor = oldest
    _ARCTIC_POSTS_CACHE[key] = posts
    return posts


def _arctic_rank_key(post: dict) -> tuple[int, int]:
    """Score first, comment count second. A post too new for Arctic Shift's
    second read shows score 1 and few comments, so on a 'top' listing it sorts
    behind posts that have settled; it still reaches a 'latest' listing."""
    return (int(post.get("score") or 0), int(post.get("num_comments") or 0))


def _arctic_listing(subreddit: str, sort: str, lookback_days: float, *, archive: bool = False) -> list[dict]:
    """A Reddit-style listing assembled from Arctic Shift.

    sort "new" is newest first. "top" and "hot" rank by score within the window
    (Arctic Shift has no server-side score sort). archive=True stands in for
    Reddit's top/all: the posts *older* than the window, best first."""
    cutoff = time.time() - max(1, int(lookback_days)) * 86400
    if archive:
        posts = _arctic_fetch_posts(subreddit, before=cutoff)
    else:
        posts = _arctic_fetch_posts(subreddit, after=cutoff)
    posts = list(posts)
    if archive or sort in {"top", "hot"}:
        posts.sort(key=_arctic_rank_key, reverse=True)
    return posts


def _arctic_pager(posts: list[dict]):
    """Serve a pre-built listing in REDDIT_LISTING_PAGE_SIZE pages with the same
    (posts, next_cursor) contract as _reddit_listing_page."""
    size = max(1, REDDIT_LISTING_PAGE_SIZE)

    def _page(after: str | None) -> tuple[list[dict], str | None]:
        start = int(after or 0)
        chunk = posts[start:start + size]
        nxt = start + size
        return chunk, (str(nxt) if nxt < len(posts) else None)

    return _page


_REDDIT_POST_ID_RE = re.compile(r"/comments/([a-z0-9]+)", re.IGNORECASE)


def _arctic_thread_payload(normalized_url: str) -> tuple[dict, list[dict]]:
    """Post and top-level comments for a thread, in the shapes Reddit's thread
    JSON uses (post data dict, list of {"kind": "t1", "data": ...} children),
    comments ordered best first as Reddit's sort=top would."""
    match = _REDDIT_POST_ID_RE.search(normalized_url or "")
    if not match:
        raise RuntimeError(f"No Reddit post id in {normalized_url!r}")
    post_id = match.group(1).lower()
    found = _arctic_get("posts/ids", {"ids": post_id})
    if not found or not isinstance(found[0], dict):
        raise RuntimeError(f"Arctic Shift has no post {post_id}")
    post_data = found[0]
    try:
        children = [c for c in _arctic_get("comments/tree", {"link_id": post_id, "limit": 100}) if isinstance(c, dict)]
    except Exception as exc:
        log(f"  Arctic Shift comments unavailable for {post_id}: {exc}")
        children = []
    children = [c for c in children if (c.get("kind") in (None, "t1")) and isinstance(c.get("data"), dict)]
    children.sort(key=lambda c: int(c["data"].get("score") or 0), reverse=True)
    return post_data, children


def _arctic_hot_posts(subreddit: str, limit: int) -> list[dict]:
    """Stand-in for /hot: the best-scoring posts of the last two days."""
    return _arctic_listing(subreddit, "hot", 2)[:limit]


def _clean_text_block(text: str) -> str:
    text = unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _normalize_reddit_user_mentions(text: str) -> str:
    text = text or ""
    text = re.sub(r"(?<!\w)/u/([A-Za-z0-9_-]+)", r"\1", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<!\w)u/([A-Za-z0-9_-]+)", r"\1", text, flags=re.IGNORECASE)
    return text


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _html_to_text(html: str, max_chars: int = 8000) -> str:
    html = re.sub(r"(?is)<(script|style|noscript).*?>.*?</\1>", " ", html)
    html = re.sub(r"(?i)</(p|div|section|article|h1|h2|h3|li|br)>", "\n", html)
    text = _clean_text_block(html)
    return _truncate(text, max_chars)


def _fetch_web_source(url: str) -> tuple[str, str]:
    try:
        raw = _fetch_url(url).decode("utf-8", errors="ignore")
    except Exception as exc:
        log(f"Failed to fetch linked URL {url}: {exc}")
        return "", ""

    title_match = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
    title = _clean_text_block(title_match.group(1)) if title_match else url
    body = _html_to_text(raw)
    return title, body


def _fetch_rss_feed_items(
    feed_url: str,
    lookback_days: int = 1,
    max_items: int = 8,
) -> list[dict]:
    """Fetch recent items from an RSS 2.0 or Atom feed using stdlib XML.
    Returns list of {title, summary, link}. Fail-open: items with unparseable
    dates pass through rather than being excluded."""
    import xml.etree.ElementTree as ET
    import email.utils

    cutoff = time.time() - max(1, lookback_days) * 86400

    try:
        raw = _fetch_url(feed_url, timeout=10)
        root = ET.fromstring(raw)
    except Exception as exc:
        log(f"RSS fetch failed for {feed_url}: {exc}")
        return []

    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[1] if "}" in tag else tag

    def _child_text(elem, name: str) -> str:
        for child in elem:
            if _strip_ns(child.tag) == name and child.text:
                return child.text.strip()
        return ""

    def _parse_date(s: str) -> float | None:
        if not s:
            return None
        # RFC 2822 (RSS pubDate)
        try:
            return email.utils.parsedate_to_datetime(s).timestamp()
        except Exception:
            pass
        # ISO 8601 (Atom published/updated)
        for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
            try:
                from datetime import datetime as _dt
                return _dt.strptime(s[:25], fmt[:len(s[:25])]).timestamp()
            except Exception:
                continue
        return None

    items: list[dict] = []
    for elem in root.iter():
        if _strip_ns(elem.tag) not in ("item", "entry"):
            continue
        title = _child_text(elem, "title")
        if not title:
            continue
        date_str = (
            _child_text(elem, "pubDate")
            or _child_text(elem, "published")
            or _child_text(elem, "updated")
        )
        pub_ts = _parse_date(date_str)
        if pub_ts is not None and pub_ts < cutoff:
            continue
        link = _child_text(elem, "link") or ""
        if not link:
            for child in elem:
                if _strip_ns(child.tag) == "link":
                    link = child.get("href", "")
                    break
        raw_summary = _child_text(elem, "description") or _child_text(elem, "summary") or ""
        summary = re.sub(r"<[^>]+>", " ", raw_summary)
        summary = re.sub(r"\s+", " ", summary).strip()[:400]
        items.append({"title": _clean_text_block(title), "summary": summary, "link": link})
        if len(items) >= max_items:
            break
    return items


# --- RSS articles --------------------------------------------------------------
# rss_feed digests a whole feed's headlines into one segment. rss_article instead
# makes one segment from one article, for feeds that publish their full text. Only
# the feed is read, never the article page.

RSS_ARTICLE_MAX_WORDS = 3000
# Code listings and screenshots: nothing a host can read out.
_RSS_ARTICLE_SKIP_TITLE_RE = re.compile(r"^(CodeSOD|Error'd)\b", re.IGNORECASE)
_RSS_ARTICLE_TAIL_RE = re.compile(
    r"(\[Advertisement\].*|The post .{0,300}? (?:appeared first on|first appeared on) .{0,80})$",
    re.IGNORECASE | re.DOTALL,
)
_RSS_ARTICLES_CACHE: dict[str, list[dict]] = {}


def _rss_articles(feed_url: str) -> list[dict]:
    """Full-text items of a feed, newest first, read once per process."""
    import email.utils
    import xml.etree.ElementTree as ET

    if feed_url in _RSS_ARTICLES_CACHE:
        return _RSS_ARTICLES_CACHE[feed_url]
    root = ET.fromstring(_fetch_url(feed_url, timeout=30))

    def _name(elem) -> str:
        return elem.tag.rsplit("}", 1)[-1]

    publication = next((_clean_text_block(e.text or "") for e in root.iter() if _name(e) == "title"), "")
    articles: list[dict] = []
    for elem in root.iter():
        if _name(elem) not in ("item", "entry"):
            continue
        fields: dict[str, str] = {}
        for child in elem:
            fields.setdefault(_name(child), "".join(child.itertext()).strip() or child.get("href", ""))
        created: float | None = None
        stamp = fields.get("pubDate") or fields.get("published") or fields.get("updated") or ""
        try:
            created = email.utils.parsedate_to_datetime(stamp).timestamp()
        except (TypeError, ValueError):
            try:
                created = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        raw = max((fields.get(k, "") for k in ("encoded", "content", "description", "summary")), key=len)
        raw = re.sub(r"(?is)<(script|style|pre)\b.*?</\1>", " ", raw)
        text = _RSS_ARTICLE_TAIL_RE.sub("", _clean_text_block(raw)).strip()
        title = _clean_text_block(fields.get("title", ""))
        if title and fields.get("link"):
            articles.append({
                "title": title,
                "link": fields["link"],
                "author": _clean_text_block(fields.get("creator") or fields.get("author") or ""),
                "publication": publication,
                "created_utc": created,
                "text": " ".join(text.split()[:RSS_ARTICLE_MAX_WORDS]),
            })
    articles.sort(key=lambda a: a["created_utc"] or 0, reverse=True)
    _RSS_ARTICLES_CACHE[feed_url] = articles
    return articles


def _fetch_rss_article_context(
    feed_url: str, lookback_days: int, used_source_keys: set[str] | None
) -> SourceContext | None:
    """The newest article in the feed this show has not used yet."""
    cutoff = time.time() - max(1, int(lookback_days)) * 86400
    min_words = _min_source_words_for("article")
    for article in _rss_articles(feed_url):
        created = article["created_utc"]
        if created and created < cutoff:
            break
        if _RSS_ARTICLE_SKIP_TITLE_RE.search(article["title"]):
            continue
        if len(article["text"].split()) < min_words:
            continue
        if _canonical_source_key("rss_article", article["link"]) in (used_source_keys or set()):
            continue
        dateline, age_instruction = _source_age_phrases(created)
        lines = [f"Publication: {article['publication']}", f"Headline: {article['title']}"]
        if article["author"]:
            lines.append(f"Written by: {article['author']}")
        if dateline:
            lines.append(dateline)
        lines.extend(["", "Article:", article["text"]])
        return SourceContext(
            source_type="rss_article",
            source_value=article["link"],
            title=article["title"],
            topic=article["title"],
            body=article["text"],
            source_material="\n".join(lines),
            format_instructions=(
                f"Credit {article['publication'] or 'the publication'} by name on air. "
                "Leave out sponsor messages, donation requests and photo credits. "
                f"{age_instruction}"
            ).strip(),
            channel=article["publication"],
            source_created_utc=created,
        )
    log(f"  No unused article in {feed_url} within {lookback_days} day(s).")
    return None


def _normalize_reddit_source(source_value: str) -> tuple[str, str]:
    value = (source_value or "").strip()
    if not value:
        return "", ""
    if value.startswith("/r/"):
        return "subreddit", value[3:].strip("/")
    if re.fullmatch(r"r/[A-Za-z0-9_]+", value):
        return "subreddit", value[2:].strip("/")
    if re.fullmatch(r"[A-Za-z0-9_]+", value):
        return "subreddit", value.strip("/")
    parsed = urllib.parse.urlparse(value if "://" in value else "https://" + value)
    path = parsed.path.rstrip("/")
    if "/comments/" in path:
        return "thread", urllib.parse.urlunparse(parsed._replace(query="", fragment=""))
    m = re.fullmatch(r"/r/([A-Za-z0-9_]+)", path)
    if m:
        return "subreddit", m.group(1)
    return "thread", urllib.parse.urlunparse(parsed._replace(query="", fragment=""))


def _canonical_source_key(source_type: str, source_value: str) -> str:
    source_type = (source_type or "").strip().lower()
    source_value = (source_value or "").strip()
    if not source_type or not source_value:
        return ""
    if source_type in {"news_briefing", "joke_api"}:
        return ""
    if source_type in {"reddit", "reddit_thread"}:
        kind, normalized = _normalize_reddit_source(source_value)
        return f"reddit:{kind}:{normalized.rstrip('/')}"
    if source_type == "reddit_subreddit":
        _, subreddit = _normalize_reddit_source(source_value)
        return f"reddit_subreddit:{subreddit.lower().lstrip('r/').lstrip('/')}"
    if source_type in {"youtube", "youtube_video"}:
        video_id = _youtube_video_id(source_value)
        return f"youtube_video:{video_id or source_value.rstrip('/')}"
    if source_type in {"youtube_channel", "youtube_playlist"}:
        return f"{source_type}:{source_value.rstrip('/')}"
    return f"{source_type}:{source_value.rstrip('/')}"


_SCRIPT_TIMESTAMP_RE = re.compile(r"_(\d{8})_(\d{6})$")


def _source_reuse_window_days() -> int:
    """How long used source material stays off-limits, in days.

    Decision B of the 2026-07-26 improvement plan: 90 days. At one to two
    listeners the repetition cost is near zero, and it is the difference
    between a subreddit being a finite source and an effectively infinite one.
    0 disables expiry, restoring the old dedupe-forever behaviour.
    """
    try:
        return max(0, int(os.environ.get("WRIT_SOURCE_REUSE_DAYS", "90")))
    except (TypeError, ValueError):
        return 90


_SOURCE_CURRENT_DAYS = 30  # anything newer than this needs no dating


def _source_age_phrases(created_utc) -> tuple[str, str]:
    """(dateline, instruction) placing a source post in time.

    Both empty for anything inside the last month — that reads as current and
    saying so would be noise. Older than that the host is told when it happened,
    because a 2016 thread narrated in the present tense is the single most
    audible tell that a segment came out of the archive (D18/D20)."""
    if not isinstance(created_utc, (int, float)) or created_utc <= 0:
        return "", ""
    try:
        posted = datetime.fromtimestamp(float(created_utc), tz=station_now().tzinfo)
    except (OverflowError, OSError, ValueError):
        return "", ""
    days = (station_now() - posted).days
    if days < _SOURCE_CURRENT_DAYS:
        return "", ""
    when = posted.strftime("%B %Y")
    if days < 365:
        months = max(1, round(days / 30))
        span = f"about {months} month{'s' if months > 1 else ''} ago"
    else:
        years = days / 365
        span = "about a year ago" if years < 1.5 else f"about {round(years)} years ago"
    return (
        f"Posted: {posted.strftime('%Y-%m-%d')} ({when}, {span})",
        f"This post is from {when}, {span} — it is not current. Place it in time as you "
        f"tell it (\"back in {posted.strftime('%Y')}\", \"a few years ago now\"). Do not "
        f"imply it happened this week, and do not invent a present-day follow-up.",
    )


def _archive_fallback_allowed() -> bool:
    """Whether this run may reach past the recency window into a source's archive.

    The scheduler sets `WRIT_ALLOW_ARCHIVE=0` for a show that is above the
    scarcity floor, or that has the archive switched off entirely. Default is
    open: a hand-run generation is an explicit request for content, and so is a
    manual job from the admin UI."""
    return str(os.environ.get("WRIT_ALLOW_ARCHIVE", "1")).strip().lower() not in {"0", "false", "no"}


def _script_is_within_window(path: Path, cutoff_stamp: str, cutoff_epoch: float) -> bool:
    """Whether a script sidecar is recent enough to still count as "used".

    Script filenames end in `_YYYYMMDD_HHMMSS` written off `station_now()`, and
    that format sorts lexicographically, so the age test is a string compare
    rather than a parsed date for every file in the directory. Anything named
    differently falls back to mtime.
    """
    match = _SCRIPT_TIMESTAMP_RE.search(path.stem)
    if match:
        return match.group(1) + match.group(2) >= cutoff_stamp
    try:
        return path.stat().st_mtime >= cutoff_epoch
    except OSError:
        return False


def _window_cutoff_stamp(window_days: int) -> tuple[str, float]:
    """The station-local `YYYYMMDDHHMMSS` string, and epoch, the window starts at.

    Empty string when `window_days` is 0 (dedupe forever). Station-local because
    script filenames are written with `station_now()` — parsing them against the
    system clock puts the boundary 9.5 hours out on this box (D13)."""
    if not window_days:
        return "", 0.0
    return (
        (station_now() - timedelta(days=window_days)).strftime("%Y%m%d%H%M%S"),
        time.time() - window_days * 86400,
    )


def _script_stamp(path: Path) -> str:
    """A script record's station-local `YYYYMMDDHHMMSS` stamp.

    From the `_YYYYMMDD_HHMMSS` filename suffix where present, else formatted
    from mtime in the station timezone so the two compare identically."""
    match = _SCRIPT_TIMESTAMP_RE.search(path.stem)
    if match:
        return match.group(1) + match.group(2)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return "00000000000000"
    tz = station_now().tzinfo
    return datetime.fromtimestamp(mtime, tz=tz).strftime("%Y%m%d%H%M%S")


def _scan_used_source_stamps(show_id: str) -> dict[str, str]:
    """Full unwindowed scan of `output/scripts/` — every source key this show has
    used, mapped to the stamp of the most recent script that used it.

    This is the original ledger implementation, kept as the index's bootstrap and
    as the reference the equivalence test asserts against."""
    stamps: dict[str, str] = {}
    if not SCRIPTS_DIR.exists():
        return stamps
    for path in SCRIPTS_DIR.glob("talk_*.json"):
        try:
            meta = json.loads(path.read_text())
        except Exception:
            continue
        if str(meta.get("show_id", "")).strip() != show_id:
            continue
        source_type = str(meta.get("source_type") or "").strip().lower()
        source_value = str(meta.get("source_value") or "").strip()
        key = _canonical_source_key(source_type, source_value)
        if not key:
            continue
        stamp = _script_stamp(path)
        if stamp > stamps.get(key, ""):
            stamps[key] = stamp
    return stamps


def _used_source_keys_by_scan(show_id: str) -> set[str]:
    """The pre-3.5 hot path: glob and `json.loads` every script in the directory.

    Superseded by the index for production use, but retained as the reference
    implementation the 3.9 equivalence test compares the index against."""
    used: set[str] = set()
    if not SCRIPTS_DIR.exists():
        return used
    window_days = _source_reuse_window_days()
    cutoff_stamp, cutoff_epoch = _window_cutoff_stamp(window_days)
    for path in SCRIPTS_DIR.glob("talk_*.json"):
        # Anything older than the re-air window is no longer "used". The check
        # is on the filename, so an expired record costs a regex rather than a
        # read and a json.loads.
        if cutoff_stamp and not _script_is_within_window(path, cutoff_stamp, cutoff_epoch):
            continue
        try:
            meta = json.loads(path.read_text())
        except Exception:
            continue
        if str(meta.get("show_id", "")).strip() != show_id:
            continue
        source_type = str(meta.get("source_type") or "").strip().lower()
        source_value = str(meta.get("source_value") or "").strip()
        key = _canonical_source_key(source_type, source_value)
        if key:
            used.add(key)
    return used


_USED_INDEX_VERSION = 1


def _used_index_path(show_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", show_id or "unknown")
    return STATE_DIR / f"used_sources_{safe}.json"


def _read_used_index(show_id: str) -> dict[str, str] | None:
    """The show's `{key: stamp}` index, or None when it has not been built yet."""
    path = _used_index_path(show_id)
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != _USED_INDEX_VERSION:
        return None
    keys = payload.get("keys")
    if not isinstance(keys, dict):
        return None
    return {str(k): str(v) for k, v in keys.items() if k}


def _write_used_index(show_id: str, stamps: dict[str, str]) -> None:
    """Persist the index atomically, dropping anything past the re-air window.

    Pruning here rather than only at read keeps the file from growing forever.
    With the window disabled (`WRIT_SOURCE_REUSE_DAYS=0`) nothing is dropped —
    dedupe-forever needs the whole history."""
    cutoff_stamp, _ = _window_cutoff_stamp(_source_reuse_window_days())
    if cutoff_stamp:
        stamps = {k: v for k, v in stamps.items() if v >= cutoff_stamp}
    payload = {
        "version": _USED_INDEX_VERSION,
        "show_id": show_id,
        "updated_at": station_iso_now(),
        "keys": stamps,
    }
    path = _used_index_path(show_id)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
        tmp.replace(path)
    except OSError as exc:
        log(f"  Could not write used-source index for {show_id}: {exc}")


def _used_source_keys_for_show(show_id: str) -> set[str]:
    """Source keys this show may not re-use yet, within the re-air window.

    Backed by a per-show index under `output/state/`, bootstrapped from a full
    scan of `output/scripts/` the first time a show is seen and appended to on
    every script write. The window is applied at read as well as at write, so
    shortening `WRIT_SOURCE_REUSE_DAYS` takes effect without a rebuild."""
    stamps = _read_used_index(show_id)
    if stamps is None:
        stamps = _scan_used_source_stamps(show_id)
        _write_used_index(show_id, stamps)
    cutoff_stamp, _ = _window_cutoff_stamp(_source_reuse_window_days())
    if not cutoff_stamp:
        return set(stamps)
    return {key for key, stamp in stamps.items() if stamp >= cutoff_stamp}


def _record_used_source(show_id: str, source_type: str, source_value: str, stamp: str) -> None:
    """Append one just-written script's source to the show's index.

    Cheap by design: the index is the hot path's only read, so keeping it current
    at write time is what makes the scan unnecessary. A show whose index does not
    exist yet is bootstrapped from the scan first, so the append never creates a
    half-populated ledger."""
    key = _canonical_source_key(source_type, source_value)
    if not key:
        return
    stamps = _read_used_index(show_id)
    if stamps is None:
        stamps = _scan_used_source_stamps(show_id)
    if stamp > stamps.get(key, ""):
        stamps[key] = stamp
    _write_used_index(show_id, stamps)


def _write_script_record(meta_path: Path, meta: dict) -> None:
    """Write a script record and index its source in one step.

    Both callers used to just `json.dump` here; the index would silently drift if
    a third one did the same, so the write goes through this."""
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)
    try:
        _record_used_source(
            str(meta.get("show_id") or "").strip(),
            str(meta.get("source_type") or "").strip().lower(),
            str(meta.get("source_value") or "").strip(),
            _script_stamp(meta_path),
        )
    except Exception as exc:
        # A segment that exists but is unindexed costs one possible repeat; a
        # segment lost to an indexing error costs the airtime. Never the latter.
        # The index rebuilds from the scripts themselves if it is deleted.
        log(f"  Could not index source for {meta.get('show_id')}: {exc}")


def _source_rule_sort_key(rule: dict) -> tuple:
    # joke_api sorts last — it's a fallback; real sources (reddit, youtube, rss) rotate first
    is_fallback = 1 if str(rule.get("type") or "") == "joke_api" else 0
    return (
        is_fallback,
        str(rule.get("type") or ""),
        str(rule.get("value") or ""),
        str(rule.get("segment_type") or ""),
    )


def _ordered_source_rules_for_show(show, show_id: str, preferred_segment_type: str | None = None) -> list[dict]:
    """Return all eligible source rules in rotation order (next-due first)."""
    rules = [_normalize_source_rule(rule) for rule in getattr(show, "source_rules", []) if isinstance(rule, dict)]
    rules = [rule for rule in rules if rule["value"]]
    if not rules:
        return []

    if preferred_segment_type and preferred_segment_type != "random":
        matching = [rule for rule in rules if rule["segment_type"] == preferred_segment_type]
        if matching:
            rules = matching

    used_keys = _used_source_keys_for_show(show_id)
    eligible: list[dict] = []
    for rule in rules:
        source_type = str(rule["type"])
        source_value = str(rule["value"])
        if source_type in {"reddit", "reddit_subreddit", "reddit_thread"}:
            if source_type != "reddit_subreddit":
                kind, _ = _normalize_reddit_source(source_value)
                source_type = "reddit_subreddit" if kind == "subreddit" else "reddit_thread"
        elif source_type in {"youtube", "youtube_video"}:
            source_type = "youtube_channel" if _is_youtube_collection_source(source_value) else "youtube_video"
        key = _canonical_source_key(source_type, source_value)
        if key and key in used_keys:
            continue
        eligible.append(rule)

    if not eligible:
        return []

    eligible = sorted(eligible, key=_source_rule_sort_key)
    if len(eligible) == 1:
        return eligible

    history_path = SCRIPTS_DIR / f".{show_id}_source_rotation.json"
    last_key = ""
    try:
        if history_path.exists():
            last_key = str(json.loads(history_path.read_text()).get("last_key") or "")
    except Exception:
        last_key = ""

    if last_key:
        for idx, rule in enumerate(eligible):
            if _rotation_key_for_rule(rule) == last_key:
                start = (idx + 1) % len(eligible)
                return eligible[start:] + eligible[:start]

    random.shuffle(eligible)
    return eligible


def _choose_source_rule_for_show(show, show_id: str, preferred_segment_type: str | None = None) -> dict | None:
    ordered = _ordered_source_rules_for_show(show, show_id, preferred_segment_type)
    return ordered[0] if ordered else None


def _rotation_key_for_rule(rule: dict) -> str:
    """Return a stable key for rotation tracking. Unlike _canonical_source_key,
    this always returns a non-empty string so the rotation can advance past every
    source type including joke_api (which has no dedup key)."""
    src_type = str(rule.get("type") or "")
    src_value = str(rule.get("value") or "")
    if src_type in {"youtube", "youtube_video"} and _is_youtube_collection_source(src_value):
        src_type = "youtube_channel"
    elif src_type in {"reddit", "reddit_thread"}:
        kind, _ = _normalize_reddit_source(src_value)
        src_type = "reddit_subreddit" if kind == "subreddit" else "reddit_thread"
    return _canonical_source_key(src_type, src_value) or f"{src_type}:{src_value}"


def _record_source_rotation(show_id: str, rule: dict | None) -> None:
    if not rule:
        return
    try:
        SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "last_key": _rotation_key_for_rule(rule),
            "updated_at": station_iso_now(),
        }
        (SCRIPTS_DIR / f".{show_id}_source_rotation.json").write_text(json.dumps(payload, indent=2))
    except Exception:
        pass


def _extract_reddit_comments(children: list[dict], limit: int = REDDIT_COMMENT_LIMIT) -> list[str]:
    comments: list[str] = []
    for child in children:
        data = (child or {}).get("data", {})
        if data.get("stickied"):
            continue
        body = _clean_text_block(data.get("body", ""))
        if not body:
            continue
        author = data.get("author", "unknown")
        score = data.get("score")
        score_text = f" ({score} upvotes)" if isinstance(score, int) else ""
        comments.append(f"- {author}{score_text}: {_truncate(_normalize_reddit_user_mentions(body), 400)}")
        if len(comments) >= limit:
            break
    return comments


def _reddit_thread_payload(normalized_url: str) -> tuple[dict, list[dict]]:
    json_url = normalized_url.rstrip("/") + ".json?limit=12&sort=top"
    payload = json.loads(_fetch_url_reddit(json_url).decode("utf-8", errors="ignore"))
    return payload[0]["data"]["children"][0]["data"], payload[1]["data"]["children"]


def _fetch_reddit_thread_context(source_value: str) -> SourceContext:
    _, normalized = _normalize_reddit_source(source_value)
    if _reddit_source_mode() == "arctic_shift":
        post_data, comments_children = _arctic_thread_payload(normalized)
    else:
        try:
            post_data, comments_children = _reddit_thread_payload(normalized)
        except Exception as exc:
            log(f"Reddit thread fetch failed for {normalized}; trying Arctic Shift: {exc}")
            post_data, comments_children = _arctic_thread_payload(normalized)

    subreddit = str(post_data.get("subreddit", "")).lower()
    story_mode = subreddit in REDDIT_STORY_SUBREDDITS
    title = _normalize_reddit_user_mentions(_clean_text_block(post_data.get("title", ""))) or "Untitled Reddit thread"
    selftext = _normalize_reddit_user_mentions(_clean_text_block(post_data.get("selftext", "")))
    permalink = "https://www.reddit.com" + post_data.get("permalink", "")
    author = post_data.get("author", "unknown")
    score = post_data.get("score", 0)
    comment_count = post_data.get("num_comments", 0)
    external_url = post_data.get("url_overridden_by_dest") or post_data.get("url") or ""

    comments = _extract_reddit_comments(comments_children)

    linked_summary = ""
    if external_url and "reddit.com" not in external_url and "redd.it" not in external_url:
        linked_title, linked_text = _fetch_web_source(external_url)
        if linked_text:
            linked_summary = (
                f"Linked material: {linked_title}\n"
                f"URL: {external_url}\n"
                f"{_truncate(linked_text, 3500)}"
            )

    created_utc = post_data.get("created_utc")
    dateline, age_instruction = _source_age_phrases(created_utc)

    source_material_parts = [
        f"Subreddit: r/{subreddit}" if subreddit else "",
        f"Thread title: {title}",
        f"Posted by: {author}",
        *([dateline] if dateline else []),
        f"Score: {score} | Comments: {comment_count}",
        f"Permalink: {permalink}",
        "",
        "Original post:",
        selftext or "[No selftext body; rely on the title, comments, and any linked material.]",
    ]
    if comments:
        source_material_parts.extend(["", "Selected comments:"] + comments)
    if linked_summary:
        source_material_parts.extend(["", linked_summary])

    format_instructions = (
        "Tell this as a story first. Preserve the emotional arc, pacing, and key beats of the original post. "
        "Only after the retelling should the host step back and reflect on how the comments reframed or amplified it."
        if story_mode else
        "Balance retelling with commentary. Treat the post as the spine of the segment, then fold in the comments as a live chorus of reaction."
    )
    if age_instruction:
        format_instructions = f"{format_instructions} {age_instruction}"

    return SourceContext(
        source_type="reddit",
        source_value=source_value,
        title=title,
        topic=title,
        body=selftext,
        comments=comments,
        source_material="\n".join(part for part in source_material_parts if part is not None),
        format_instructions=format_instructions,
        subreddit=subreddit,
        story_mode=story_mode,
        source_created_utc=float(created_utc) if isinstance(created_utc, (int, float)) else None,
    )


def _reddit_context_from_listing_post(post_data: dict) -> SourceContext:
    subreddit = str(post_data.get("subreddit", "")).lower()
    story_mode = subreddit in REDDIT_STORY_SUBREDDITS
    title = _normalize_reddit_user_mentions(_clean_text_block(post_data.get("title", ""))) or "Untitled Reddit thread"
    selftext = _normalize_reddit_user_mentions(_clean_text_block(post_data.get("selftext", "")))
    permalink_path = str(post_data.get("permalink", "")).strip()
    permalink = f"{_reddit_thread_base()}{permalink_path}" if permalink_path.startswith("/") else permalink_path
    author = post_data.get("author", "unknown")
    score = post_data.get("score", 0)
    comment_count = post_data.get("num_comments", 0)
    external_url = post_data.get("url_overridden_by_dest") or post_data.get("url") or ""

    linked_summary = ""
    if external_url and "reddit.com" not in external_url and "redd.it" not in external_url:
        linked_title, linked_text = _fetch_web_source(external_url)
        if linked_text:
            linked_summary = (
                f"Linked material: {linked_title}\n"
                f"URL: {external_url}\n"
                f"{_truncate(linked_text, 3500)}"
            )

    created_utc = post_data.get("created_utc")
    dateline, age_instruction = _source_age_phrases(created_utc)

    source_material_parts = [
        f"Subreddit: r/{subreddit}" if subreddit else "",
        f"Thread title: {title}",
        f"Posted by: {author}",
        *([dateline] if dateline else []),
        f"Score: {score} | Comments: {comment_count}",
        f"Permalink: {permalink}" if permalink else "",
        "",
        "Original post:",
        selftext or "[Thread JSON was unavailable. Rely on the title, listing metadata, and any linked material.]",
    ]
    if linked_summary:
        source_material_parts.extend(["", linked_summary])

    format_instructions = (
        "Tell this as a story first. Preserve the emotional arc and key beats from the post title and body. "
        "If comments are unavailable, focus on the original post and any linked material."
        if story_mode else
        "Balance retelling with commentary. Treat the post title and body as the spine of the segment. "
        "If Reddit comments are unavailable, do not invent them; reflect on the post itself and any linked material."
    )
    if age_instruction:
        format_instructions = f"{format_instructions} {age_instruction}"

    return SourceContext(
        source_type="reddit",
        source_value=permalink or title,
        title=title,
        topic=title,
        body=selftext,
        comments=[],
        source_material="\n".join(part for part in source_material_parts if part is not None),
        format_instructions=format_instructions,
        subreddit=subreddit,
        story_mode=story_mode,
        source_created_utc=float(created_utc) if isinstance(created_utc, (int, float)) else None,
    )


def _pullpush_fetch_subreddit_posts(
    subreddit: str,
    *,
    lookback_days: int = 7,
    selection_strategy: str = "latest",
) -> list[dict]:
    strategy = (selection_strategy or "latest").strip().lower()
    def _fetch(*, include_after: bool) -> list[dict]:
        params = {
            "subreddit": subreddit,
            "size": "50",
            "sort": "desc",
            "sort_type": "created_utc",
        }
        if include_after:
            after = int(time.time() - max(1, int(lookback_days)) * 86400)
            params["after"] = str(after)
        url = f"{_pullpush_base()}/reddit/search/submission/?{urllib.parse.urlencode(params)}"
        payload = json.loads(_fetch_url(url).decode("utf-8", errors="ignore"))
        data = payload.get("data") if isinstance(payload, dict) else []
        return [item for item in (data or []) if isinstance(item, dict)]

    posts = _fetch(include_after=True)
    if not posts:
        log(
            f"PullPush has no posts for r/{subreddit} within the last {lookback_days} day(s); "
            "retrying without the recency filter."
        )
        posts = _fetch(include_after=False)
    if strategy in {"top", "popular"}:
        posts.sort(key=lambda item: int(item.get("score") or 0), reverse=True)
    elif strategy == "random":
        random.shuffle(posts)
    else:
        posts.sort(key=lambda item: float(item.get("created_utc") or 0), reverse=True)
    return posts


# --- PullPush archive ---------------------------------------------------------
# On 2026-12-22 Arctic Shift went down too. PullPush still answers, but has no
# posts after mid-October 2026, takes 15-70 s a request and returns 429 when a
# job asks once per slot. Stories do not date, so for these subreddits a dead
# feed is covered from their best posts of past years instead. Each past year is
# fetched once and kept on disk, at most one new year per generation job.

PULLPUSH_ARCHIVE_TIMEOUT_SECONDS = int(os.environ.get("WRIT_PULLPUSH_ARCHIVE_TIMEOUT", "120"))
PULLPUSH_ARCHIVE_FIRST_YEAR = 2014
PULLPUSH_ARCHIVE_ATTEMPTS = 3  # only while nothing is on disk yet
PULLPUSH_ARCHIVE_RETRY_SECONDS = 20.0
_PULLPUSH_ARCHIVE_FIELDS = (
    "id", "subreddit", "permalink", "title", "selftext", "created_utc", "num_comments",
    "score", "author", "over_18", "stickied", "url", "url_overridden_by_dest",
)
_PULLPUSH_ARCHIVE_CACHE: dict[str, list[dict]] = {}


def _pullpush_archive_enabled(subreddit: str) -> bool:
    names = os.environ.get("WRIT_REDDIT_ARCHIVE_SUBS", "nosleep,talesfromtechsupport")
    return subreddit.lower() in {name.strip().lower() for name in names.split(",") if name.strip()}


def _pullpush_archive_path(subreddit: str, year: int) -> Path:
    return STATE_DIR / "reddit_archive" / f"{subreddit.lower()}_{year}.json"


def _pullpush_fetch_archive_year(subreddit: str, year: int) -> list[dict]:
    """Fetch r/subreddit's best-scoring posts of one year and save them."""
    params = {
        "subreddit": subreddit,
        "size": "100",
        "sort": "desc",
        "sort_type": "score",
        "after": str(int(datetime(year, 1, 1).timestamp())),
        "before": str(int(datetime(year + 1, 1, 1).timestamp())),
    }
    url = f"{_pullpush_base()}/reddit/search/submission/?{urllib.parse.urlencode(params)}"
    raw = _fetch_url(url, timeout=PULLPUSH_ARCHIVE_TIMEOUT_SECONDS)
    payload = json.loads(raw.decode("utf-8", errors="ignore"))
    data = payload.get("data") if isinstance(payload, dict) else None
    posts = [
        {field: item[field] for field in _PULLPUSH_ARCHIVE_FIELDS if field in item}
        for item in (data or [])
        if isinstance(item, dict)
        and str(item.get("selftext") or "").strip() not in {"", "[removed]", "[deleted]"}
    ]
    if not posts:
        # Not saved: an empty answer is more likely a bad day than an empty year.
        raise RuntimeError(f"PullPush returned no readable r/{subreddit} posts for {year}")
    path = _pullpush_archive_path(subreddit, year)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(posts), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        log(f"  Could not save the r/{subreddit} {year} archive: {exc}")
    return posts


def _pullpush_archive_posts(subreddit: str) -> list[dict]:
    """Every saved archive post for r/subreddit, adding one missing year first.

    Runs once per process, success or not, so a job's later slots cost no
    request. Retries only when there is nothing on disk to fall back on."""
    key = subreddit.lower()
    if key in _PULLPUSH_ARCHIVE_CACHE:
        return _PULLPUSH_ARCHIVE_CACHE[key]
    posts: list[dict] = []
    missing: list[int] = []
    for year in range(PULLPUSH_ARCHIVE_FIRST_YEAR, station_now().year):
        try:
            saved = json.loads(_pullpush_archive_path(subreddit, year).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            missing.append(year)
            continue
        posts.extend(saved)
    random.shuffle(missing)
    attempts = 1 if posts else PULLPUSH_ARCHIVE_ATTEMPTS
    for attempt, year in enumerate(missing[:attempts]):
        if attempt:
            time.sleep(PULLPUSH_ARCHIVE_RETRY_SECONDS)
        try:
            posts.extend(_pullpush_fetch_archive_year(subreddit, year))
            break
        except Exception as exc:
            log(f"  PullPush archive for r/{subreddit} {year} failed: {exc}")
    _PULLPUSH_ARCHIVE_CACHE[key] = posts
    return posts


def _fetch_reddit_subreddit_context(source_value: str) -> SourceContext:
    _, subreddit = _normalize_reddit_source(source_value)
    listing_url = f"{_reddit_listing_base()}/r/{subreddit}/hot.json?limit=8"
    posts = []
    allow_nsfw = _reddit_allow_nsfw()
    try:
        payload = json.loads(_fetch_url_reddit(listing_url).decode("utf-8", errors="ignore"))
        for child in payload.get("data", {}).get("children", []):
            data = child.get("data", {})
            if data.get("stickied") or (not allow_nsfw and data.get("over_18")):
                continue
            title = _clean_text_block(data.get("title", ""))
            if not title:
                continue
            posts.append(data)
            if len(posts) >= 5:
                break
    except Exception as exc:
        log(f"Reddit hot listing blocked for r/{subreddit}; using PullPush fallback: {exc}")
        posts = _pullpush_fetch_subreddit_posts(subreddit, lookback_days=7, selection_strategy="popular")[:5]
    if not posts:
        raise RuntimeError(f"No usable posts found for r/{subreddit}")

    chosen = posts[0]
    permalink = f"{_reddit_thread_base()}{chosen.get('permalink', '')}"
    try:
        return _fetch_reddit_thread_context(permalink)
    except Exception as exc:
        log(f"Reddit thread fetch blocked for {permalink}; using listing fallback: {exc}")
        return _reddit_context_from_listing_post(chosen)


def _reddit_listing_url(subreddit: str, sort: str, t: str = "") -> str:
    url = f"{_reddit_listing_base()}/r/{subreddit}/{sort}.json?limit={REDDIT_LISTING_PAGE_SIZE}"
    if sort == "top" and t:
        url += f"&t={t}"
    return url


def _reddit_listing_page(url: str, after: str | None = None) -> tuple[list[dict], str | None]:
    """Fetch one page of a Reddit listing.

    Returns the page's post dicts and the cursor for the next page (None when
    the listing has no more)."""
    page_url = f"{url}&after={urllib.parse.quote(after)}" if after else url
    payload = json.loads(_fetch_url_reddit(page_url).decode("utf-8", errors="ignore"))
    data = payload.get("data", {}) if isinstance(payload, dict) else {}
    posts = [(child or {}).get("data", {}) for child in (data.get("children") or [])]
    return [post for post in posts if isinstance(post, dict) and post], (data.get("after") or None)


def _usable_listing_posts(
    raw_posts: list[dict],
    *,
    cutoff: float,
    allow_nsfw: bool,
) -> tuple[list[dict], int]:
    """Drop stickied, NSFW-when-not-allowed, untitled and too-old posts.

    Returns the survivors and how many were dropped for being older than
    `cutoff` — the caller uses that to decide whether paging further is
    pointless on a chronological listing."""
    usable: list[dict] = []
    stale = 0
    for data in raw_posts:
        if data.get("stickied") or (not allow_nsfw and data.get("over_18")):
            continue
        created = data.get("created_utc")
        if cutoff and isinstance(created, (int, float)) and created < cutoff:
            stale += 1
            continue
        if not _clean_text_block(data.get("title", "")):
            continue
        usable.append(data)
    return usable, stale


def _choose_unused_listing_post(
    posts: list[dict],
    *,
    used_source_keys: set[str],
    min_source_words: int,
    count_comments: bool,
    shuffle: bool = False,
) -> tuple[dict | None, int]:
    """First post that is neither already used nor too small to fill the
    segment. Returns it with the number skipped for being too small."""
    candidates = posts[:]
    if shuffle:
        random.shuffle(candidates)
    too_small = 0
    for post in candidates:
        permalink = f"{_reddit_thread_base()}{post.get('permalink', '')}"
        if _canonical_source_key("reddit_thread", permalink) in used_source_keys:
            continue
        # Padding a thin post out to the segment's minimum runtime makes the
        # model repeat itself, so skip it rather than pay for a thread fetch.
        if min_source_words and _listing_post_source_words(post, count_comments) < min_source_words:
            too_small += 1
            continue
        return post, too_small
    return None, too_small


def _fetch_reddit_subreddit_context_with_strategy(
    source_value: str,
    lookback_days: int = 7,
    selection_strategy: str = "latest",
    used_source_keys: set[str] | None = None,
    segment_type: str = "",
) -> SourceContext:
    _, subreddit = _normalize_reddit_source(source_value)
    strategy = (selection_strategy or "latest").strip().lower()
    sort = {
        "latest": "new",
        "top": "top",
        "popular": "hot",
        "random": "new",
    }.get(strategy, "new")
    t = ""
    if sort == "top":
        if lookback_days <= 1:
            t = "day"
        elif lookback_days <= 7:
            t = "week"
        elif lookback_days <= 30:
            t = "month"
        else:
            t = "year"

    cutoff = time.time() - max(1, int(lookback_days)) * 86400
    allow_nsfw = _reddit_allow_nsfw()
    if used_source_keys is None:
        used_source_keys = set()
    min_source_words = _min_source_words_for(segment_type)
    count_comments = _segment_counts_comments(segment_type)

    seen_ids: set[str] = set()
    stats = {"scanned": 0, "too_small": 0}

    def _scan(fetch_page, scan_cutoff: float, chronological: bool, max_pages: int | None = None) -> dict | None:
        """Page through a listing, stopping at the first usable post.
        fetch_page(after) returns (posts, next_cursor)."""
        after: str | None = None
        for page in range(max(1, max_pages or REDDIT_MAX_LISTING_PAGES)):
            raw, after = fetch_page(after)
            if not raw:
                break
            stats["scanned"] += len(raw)
            usable, stale = _usable_listing_posts(raw, cutoff=scan_cutoff, allow_nsfw=allow_nsfw)
            fresh = []
            for post in usable:
                post_id = str(post.get("id") or post.get("permalink") or "")
                if post_id and post_id in seen_ids:
                    continue
                if post_id:
                    seen_ids.add(post_id)
                fresh.append(post)
            chosen, too_small = _choose_unused_listing_post(
                fresh,
                used_source_keys=used_source_keys,
                min_source_words=min_source_words,
                count_comments=count_comments,
                shuffle=(strategy == "random"),
            )
            stats["too_small"] += too_small
            if chosen is not None:
                if page:
                    log(f"  r/{subreddit}: found an unused post on listing page {page + 1}")
                return chosen
            if not after:
                break
            # On a newest-first listing an all-stale page means every later
            # page is older still — paging on only burns requests.
            if chronological and scan_cutoff and stale and not usable:
                break
        return None

    def _reddit_pages(url: str):
        return lambda after: _reddit_listing_page(url, after)

    arctic_pages = max(1, -(-ARCTIC_SHIFT_MAX_PAGES * ARCTIC_SHIFT_PAGE_SIZE // max(1, REDDIT_LISTING_PAGE_SIZE)))

    def _scan_arctic(*, archive: bool = False) -> dict | None:
        listing = _arctic_listing(subreddit, sort, lookback_days, archive=archive)
        return _scan(
            _arctic_pager(listing),
            0.0 if archive else cutoff,
            chronological=(sort == "new" and not archive),
            max_pages=arctic_pages,
        )

    chosen: dict | None = None
    listing_blocked = False
    use_arctic = _reddit_source_mode() == "arctic_shift"
    if use_arctic:
        try:
            chosen = _scan_arctic()
        except Exception as exc:
            log(f"Arctic Shift listing failed for r/{subreddit}; using PullPush fallback: {exc}")
            listing_blocked = True
    else:
        try:
            chosen = _scan(_reddit_pages(_reddit_listing_url(subreddit, sort, t)), cutoff, chronological=(sort == "new"))
        except Exception as exc:
            log(f"Reddit {sort} listing blocked for r/{subreddit}; retrying hot listing: {exc}")
            try:
                chosen = _scan(_reddit_pages(_reddit_listing_url(subreddit, "hot")), cutoff, chronological=False)
            except Exception as exc2:
                log(f"Reddit listing API failed for r/{subreddit}; trying Arctic Shift: {exc2}")
                try:
                    chosen = _scan_arctic()
                    use_arctic = True
                except Exception as exc3:
                    log(f"Arctic Shift listing failed for r/{subreddit}; using PullPush fallback: {exc3}")
                    listing_blocked = True

    if chosen is None and not listing_blocked:
        # The show's recency window is dry. A subreddit with fifteen years of
        # archive is not exhausted after six weeks — but on a slow subreddit
        # that is true on *every* generation, and reaching in every time turns
        # the show into an archive channel (D20). So it opens only when the show
        # is genuinely scarce; otherwise report cold and let what is on disk air.
        if _archive_fallback_allowed():
            log(
                f"  r/{subreddit}: nothing unused within {lookback_days} day(s) "
                f"after {stats['scanned']} post(s); widening to top/all."
            )
            try:
                if use_arctic:
                    chosen = _scan_arctic(archive=True)
                else:
                    chosen = _scan(_reddit_pages(_reddit_listing_url(subreddit, "top", "all")), 0.0, chronological=False)
            except Exception as exc:
                log(f"  r/{subreddit} archive listing failed: {exc}")
        else:
            log(
                f"  r/{subreddit}: nothing unused within {lookback_days} day(s) "
                f"after {stats['scanned']} post(s); archive held back "
                f"(show is above the scarcity floor)."
            )

    if chosen is None and listing_blocked and _pullpush_archive_enabled(subreddit):
        posts = _pullpush_archive_posts(subreddit)
        stats["scanned"] += len(posts)
        usable, _ = _usable_listing_posts(posts, cutoff=0.0, allow_nsfw=allow_nsfw)
        chosen, too_small = _choose_unused_listing_post(
            usable,
            used_source_keys=used_source_keys,
            min_source_words=min_source_words,
            count_comments=count_comments,
            shuffle=True,
        )
        stats["too_small"] += too_small
        if chosen is not None:
            log(f"  r/{subreddit}: feed is down; using an older post from the archive ({len(posts)} saved)")

    if chosen is None and listing_blocked:
        posts = _pullpush_fetch_subreddit_posts(
            subreddit,
            lookback_days=lookback_days,
            selection_strategy=selection_strategy,
        )
        stats["scanned"] += len(posts)
        usable, _ = _usable_listing_posts(posts, cutoff=0.0, allow_nsfw=allow_nsfw)
        chosen, too_small = _choose_unused_listing_post(
            usable,
            used_source_keys=used_source_keys,
            min_source_words=min_source_words,
            count_comments=count_comments,
            shuffle=(strategy == "random"),
        )
        stats["too_small"] += too_small

    if stats["too_small"]:
        log(
            f"  Skipped {stats['too_small']} r/{subreddit} post(s) under "
            f"{min_source_words} usable words for {segment_type or 'segment'}"
        )
    if chosen is None:
        if not stats["scanned"]:
            raise RuntimeError(f"No usable posts found for r/{subreddit}")
        if stats["too_small"]:
            raise RuntimeError(
                f"No r/{subreddit} post large enough for {segment_type or 'segment'} "
                f"(need {min_source_words}+ usable words)"
            )
        if not _archive_fallback_allowed():
            raise RuntimeError(
                f"No unused posts found for r/{subreddit} "
                f"({stats['scanned']} scanned; archive held back above the scarcity floor)"
            )
        raise RuntimeError(
            f"No unused posts found for r/{subreddit} "
            f"({stats['scanned']} scanned, including the archive)"
        )
    permalink = f"{_reddit_thread_base()}{chosen.get('permalink', '')}"
    try:
        return _fetch_reddit_thread_context(permalink)
    except Exception as exc:
        log(f"Reddit thread fetch blocked for {permalink}; using listing fallback: {exc}")
        return _reddit_context_from_listing_post(chosen)


_BUNDLE_PLACEHOLDER_TEXTS = {"[removed]", "[deleted]", "self", ""}


def _bundle_listing_posts(subreddit: str, lookback_days: int, selection_strategy: str) -> list[dict]:
    """Fetch a listing of posts from Reddit's API for bundle use (returns raw post dicts)."""
    strategy = (selection_strategy or "latest").strip().lower()
    sort = {"latest": "new", "top": "top", "popular": "hot", "random": "new"}.get(strategy, "new")
    url = f"{_reddit_listing_base()}/r/{subreddit}/{sort}.json?limit=50"
    if sort == "top":
        url += f"&t={'day' if lookback_days <= 1 else 'week' if lookback_days <= 7 else 'month'}"
    cutoff = time.time() - max(1, int(lookback_days)) * 86400
    raw: list[dict] = []
    if _reddit_source_mode() != "arctic_shift":
        try:
            payload = json.loads(_fetch_url_reddit(url).decode("utf-8", errors="ignore"))
            raw = [(child or {}).get("data", {}) for child in payload.get("data", {}).get("children", [])]
        except Exception as exc:
            log(f"  Bundle listing fetch failed for r/{subreddit}; trying Arctic Shift: {exc}")
            raw = []
        else:
            if not raw:
                return []
    if not raw:
        try:
            raw = _arctic_listing(subreddit, sort, lookback_days)[:50]
        except Exception as exc:
            log(f"  Arctic Shift bundle listing failed for r/{subreddit}: {exc}")
            return []
    posts: list[dict] = []
    for data in raw:
        if not isinstance(data, dict) or data.get("stickied"):
            continue
        created = data.get("created_utc")
        if isinstance(created, (int, float)) and created < cutoff:
            continue
        if data.get("title"):
            posts.append(data)
    return posts


def _usable_bundle_post(p: dict) -> tuple[str, str] | None:
    title = _normalize_reddit_user_mentions(_clean_text_block(p.get("title", "")))
    selftext_raw = _normalize_reddit_user_mentions(_clean_text_block(p.get("selftext", "")))
    selftext = "" if selftext_raw in _BUNDLE_PLACEHOLDER_TEXTS else selftext_raw
    if len(title) < 15:
        return None
    return title, selftext


def _fetch_reddit_bundle(
    source_value: str,
    *,
    lookback_days: int = 7,
    selection_strategy: str = "latest",
    used_source_keys: set[str] | None = None,
    n_min: int = 5,
    n_max: int = 10,
) -> SourceContext | None:
    """Fetch multiple Reddit posts and bundle them as a single SourceContext for joke segments."""
    _, subreddit = _normalize_reddit_source(source_value)
    if used_source_keys is None:
        used_source_keys = set()

    # Try listing API first (full selftext, current posts), fall back to PullPush
    posts = _bundle_listing_posts(subreddit, lookback_days, selection_strategy)
    if not posts:
        log(f"  Bundle listing blocked for r/{subreddit}; trying PullPush.")
        try:
            posts = _pullpush_fetch_subreddit_posts(
                subreddit,
                lookback_days=lookback_days,
                selection_strategy=selection_strategy,
            )
        except Exception as exc:
            log(f"  Reddit bundle fetch failed for r/{subreddit}: {exc}")
            return None

    # Filter already-used and non-joke posts
    unused_posts = [
        p for p in posts
        if _canonical_source_key(
            "reddit_thread",
            f"{_reddit_thread_base()}{p.get('permalink', '')}",
        ) not in used_source_keys
    ]
    if len(unused_posts) < n_min and len(posts) >= n_min:
        unused_posts = posts  # relax dedup if not enough fresh posts

    usable = [(p, _usable_bundle_post(p)) for p in unused_posts]
    usable = [(p, content) for p, content in usable if content is not None]

    if len(usable) < n_min:
        log(f"  Not enough usable joke posts in r/{subreddit}: {len(usable)} after filtering")
        return None

    n = min(random.randint(n_min, n_max), len(usable))
    chosen_pairs = usable[:n]

    parts = [f"Subreddit: r/{subreddit}", ""]
    for post, (title, selftext) in chosen_pairs:
        parts.append("---")
        parts.append(title)
        if selftext:
            parts.append(selftext)
        parts.append("")

    chosen = [p for p, _ in chosen_pairs]

    # Mark all chosen threads as used for this run
    for post in chosen:
        permalink = f"{_reddit_thread_base()}{post.get('permalink', '')}"
        used_source_keys.add(_canonical_source_key("reddit_thread", permalink))

    return SourceContext(
        source_type="reddit_subreddit",
        source_value=f"/r/{subreddit}",
        title=f"r/{subreddit} jokes ({n} items)",
        topic=f"Dark jokes from r/{subreddit}",
        source_material="\n".join(parts),
        subreddit=subreddit,
    )


def _build_reddit_story_script(source_context: SourceContext) -> str:
    title = (source_context.title or "").strip()
    body = (source_context.body or "").strip()
    parts = []
    if title:
        parts.append(title)
    if body:
        parts.append(body)
    script = "\n\n".join(parts).strip()
    script = _normalize_reddit_story_text(script)
    return script or (source_context.source_material or source_context.title or "")


def _youtube_video_id(source_value: str) -> str:
    value = (source_value or "").strip()
    if not value:
        return ""
    parsed = urllib.parse.urlparse(value if "://" in value else "https://" + value)
    query = urllib.parse.parse_qs(parsed.query)
    if "v" in query and query["v"]:
        return query["v"][0]
    path_parts = [part for part in parsed.path.split("/") if part]
    if parsed.netloc.endswith("youtu.be") and path_parts:
        return path_parts[0]
    if "shorts" in path_parts:
        idx = path_parts.index("shorts")
        if idx + 1 < len(path_parts):
            return path_parts[idx + 1]
    if "embed" in path_parts:
        idx = path_parts.index("embed")
        if idx + 1 < len(path_parts):
            return path_parts[idx + 1]
    return path_parts[-1] if path_parts else value


def _normalize_youtube_source(source_value: str) -> str:
    value = (source_value or "").strip()
    if not value:
        return ""
    if "://" in value:
        return value
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return f"https://www.youtube.com/watch?v={value}"
    return f"https://www.youtube.com/watch?v={value}"


def _is_youtube_collection_source(source_value: str) -> bool:
    value = (source_value or "").strip()
    if not value:
        return False
    parsed = urllib.parse.urlparse(value if "://" in value else "https://" + value)
    path_parts = [part for part in parsed.path.split("/") if part]
    if parsed.netloc.endswith("youtu.be"):
        return False
    if any(part.startswith("@") for part in path_parts) or "playlist" in path_parts or "channel" in path_parts:
        return True
    return False


def _youtube_collection_url(source_value: str) -> str:
    value = (source_value or "").strip()
    if not value:
        return ""
    parsed = urllib.parse.urlparse(value if "://" in value else "https://" + value)
    path_parts = [part for part in parsed.path.split("/") if part]
    if parsed.netloc.endswith("youtu.be"):
        return value
    if "playlist" in path_parts:
        return value
    if path_parts and path_parts[-1] == "videos":
        return value
    if any(part.startswith("@") for part in path_parts) or "channel" in path_parts:
        new_path = parsed.path.rstrip("/") + "/videos"
        return urllib.parse.urlunparse(parsed._replace(path=new_path))
    return value


def _show_value(show, key: str, default=None):
    if isinstance(show, dict):
        return show.get(key, default)
    return getattr(show, key, default)


def _run_yt_dlp(args: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "yt_dlp", *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _read_webvtt_text(path: Path) -> str:
    try:
        raw = path.read_text(errors="ignore")
    except Exception:
        return ""
    lines: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("WEBVTT"):
            continue
        if re.match(r"^\d+$", line):
            continue
        if "-->" in line:
            continue
        line = re.sub(r"<[^>]+>", "", line)
        if line:
            lines.append(line)
    text = re.sub(r"\s+", " ", " ".join(lines)).strip()
    return _truncate(text, 7000)


def _download_youtube_assets(source_value: str) -> tuple[dict, Path | None, str, str]:
    YOUTUBE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    source_url = _normalize_youtube_source(source_value)
    video_id = _youtube_video_id(source_value)
    video_dir = YOUTUBE_CACHE_DIR / video_id
    video_dir.mkdir(parents=True, exist_ok=True)
    info_path = video_dir / "info.json"

    if info_path.exists():
        try:
            info = json.loads(info_path.read_text())
        except Exception:
            info = {}
    else:
        info = {}

    if not info:
        meta = _run_yt_dlp(["--dump-single-json", "--no-playlist", "--skip-download", source_url], timeout=120)
        if meta.returncode != 0 or not meta.stdout.strip():
            raise RuntimeError(meta.stderr.strip() or "yt-dlp metadata fetch failed")
        info = json.loads(meta.stdout)
        info_path.write_text(json.dumps(info, indent=2))

    audio_path: Path | None = None
    cached_audio = info.get("_cached_audio_path", "")
    if cached_audio:
        cached_audio_path = Path(cached_audio)
        if cached_audio_path.exists():
            audio_path = cached_audio_path

    if audio_path is None:
        audio_tmpl = str(video_dir / f"{video_id}.%(ext)s")
        dl = _run_yt_dlp([
            "--no-playlist",
            "-x",
            "--audio-format",
            "mp3",
            # The Icecast mount re-encodes to 96 kbps, so downloading at yt-dlp's
            # best (quality 0, ~24 MB/video) buys nothing audible and costs ~5x
            # the transient disk. Overridable for anyone who disagrees.
            "--audio-quality",
            os.environ.get("WRIT_YTDLP_AUDIO_QUALITY", "128K"),
            "-o",
            audio_tmpl,
            source_url,
        ], timeout=900)
        if dl.returncode != 0:
            raise RuntimeError(dl.stderr.strip() or "yt-dlp audio download failed")
        candidates = sorted(video_dir.glob(f"{video_id}.*"), key=lambda p: p.stat().st_mtime, reverse=True)
        audio_path = next((p for p in candidates if p.suffix.lower() in {".mp3", ".m4a", ".webm", ".opus", ".wav"}), None)
        if audio_path:
            info["_cached_audio_path"] = str(audio_path)
            info_path.write_text(json.dumps(info, indent=2))

    transcript = ""
    captions = sorted(video_dir.glob(f"{video_id}*.vtt"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not captions:
        sub_dl = _run_yt_dlp([
            "--no-playlist",
            "--skip-download",
            "--write-auto-subs",
            "--write-subs",
            "--sub-langs",
            "en.*,en",
            "--sub-format",
            "vtt",
            "-o",
            str(video_dir / f"{video_id}.%(ext)s"),
            source_url,
        ], timeout=300)
        if sub_dl.returncode == 0:
            captions = sorted(video_dir.glob(f"{video_id}*.vtt"), key=lambda p: p.stat().st_mtime, reverse=True)
    if captions:
        transcript = _read_webvtt_text(captions[0])

    return info, audio_path if audio_path and audio_path.exists() else None, transcript, video_id


def _youtube_entry_url(entry: dict) -> str:
    """Watch URL for a flat-playlist entry, or "" when it carries no id."""
    vid = entry.get("id") or entry.get("url") or entry.get("webpage_url") or ""
    if not isinstance(vid, str) or not vid:
        return ""
    return vid if vid.startswith("http") else f"https://www.youtube.com/watch?v={vid}"


def _youtube_entry_is_recent(entry: dict, cutoff: float) -> bool:
    """True when an entry is inside the lookback window, or carries no date.

    Flat-playlist entries frequently have neither field; treating those as
    recent preserves the previous behaviour of not filtering them out."""
    timestamp = entry.get("timestamp")
    if isinstance(timestamp, (int, float)):
        return timestamp >= cutoff
    upload_date = entry.get("upload_date")
    if isinstance(upload_date, str) and re.fullmatch(r"\d{8}", upload_date):
        try:
            return datetime.strptime(upload_date, "%Y%m%d").timestamp() >= cutoff
        except ValueError:
            return True
    return True


def _select_youtube_video_url_from_collection(
    source_value: str,
    lookback_days: int = 7,
    selection_strategy: str = "latest",
    used_source_keys: set[str] | None = None,
) -> str:
    source_url = _youtube_collection_url(_normalize_youtube_source(source_value))
    meta = _run_yt_dlp([
        "--flat-playlist",
        "--dump-single-json",
        "--skip-download",
        "--playlist-end",
        str(max(1, YOUTUBE_COLLECTION_DEPTH)),
        source_url,
    ], timeout=240)
    if meta.returncode != 0 or not meta.stdout.strip():
        raise RuntimeError(meta.stderr.strip() or "yt-dlp playlist fetch failed")
    payload = json.loads(meta.stdout)
    entries = payload.get("entries", []) if isinstance(payload, dict) else []
    cutoff = time.time() - max(1, int(lookback_days)) * 86400
    catalogue: list[dict] = []
    recent: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("ie_key") == "YoutubeTab":
            continue
        if not _clean_text_block(entry.get("title", "")):
            continue
        catalogue.append(entry)
        if _youtube_entry_is_recent(entry, cutoff):
            recent.append(entry)
    if not catalogue:
        raise RuntimeError("No usable YouTube entries found")
    if used_source_keys is None:
        used_source_keys = set()
    shuffle = (selection_strategy or "latest").strip().lower() == "random"

    def _first_unused(pool: list[dict]) -> dict | None:
        ordered = pool[:]
        if shuffle:
            random.shuffle(ordered)
        for entry in ordered:
            url = _youtube_entry_url(entry)
            if url and _canonical_source_key("youtube_video", url) not in used_source_keys:
                return entry
        return None

    chosen = _first_unused(recent)
    if chosen is None and len(catalogue) > len(recent):
        # The recency window is what starves youtube-ai: four channels on
        # lookback_days=1 that do not upload daily. A channel's back catalogue
        # is still unaired material, so use it before failing.
        log(
            f"  YouTube: nothing unused in the last {lookback_days} day(s) "
            f"({len(recent)} of {len(catalogue)} entries); widening to the back catalogue."
        )
        chosen = _first_unused(catalogue)
    if chosen is None:
        raise RuntimeError(
            f"No unused YouTube entries found ({len(catalogue)} scanned, including the back catalogue)"
        )
    url = _youtube_entry_url(chosen)
    if url:
        return url
    raise RuntimeError("Could not resolve a YouTube video URL from the collection")


def _fetch_youtube_context(source_value: str) -> SourceContext:
    info, audio_path, transcript, video_id = _download_youtube_assets(source_value)
    title = _clean_text_block(info.get("title", "")) or f"YouTube video {video_id}"
    channel = _clean_text_block(info.get("channel") or info.get("uploader") or "")
    description = _clean_text_block(info.get("description", ""))
    duration = info.get("duration")
    webpage_url = info.get("webpage_url") or source_value

    source_parts = [
        f"Video title: {title}",
        f"Channel: {channel}" if channel else "",
        f"Duration: {int(duration)} seconds" if isinstance(duration, (int, float)) else "",
        f"URL: {webpage_url}",
        "",
        "Video description:",
        description or "[No description available.]",
    ]
    if transcript:
        source_parts.extend([
            "",
            "Transcript / captions:",
            transcript,
        ])
    if audio_path:
        source_parts.extend([
            "",
            f"Cached audio file: {audio_path}",
        ])

    return SourceContext(
        source_type="youtube",
        source_value=source_value,
        title=title,
        topic=title,
        body=transcript or description,
        transcript=transcript,
        source_material="\n".join(part for part in source_parts if part is not None),
        format_instructions=(
            "Use the video's transcript and metadata as source material. "
            "If the transcript is sparse or missing, ground the segment in the title, description, and audio-derived notes. "
            "Do not invent factual details that are not supported by the source."
        ),
        channel=channel,
        duration_seconds=float(duration) if isinstance(duration, (int, float)) else None,
        audio_path=str(audio_path) if audio_path else "",
        transcript_source="captions" if transcript else "",
    )


def _normalize_reddit_story_text(text: str) -> str:
    """Remove Reddit/Markdown noise while keeping the post content intact."""
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return ""

    # Turn markdown links into plain text labels.
    text = re.sub(r"\[([^\]]+)\]\((?:https?://|/)[^)]+\)", r"\1", text)
    # Drop fenced code blocks and inline code markers that TTS reads awkwardly.
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = text.replace("`", "")
    # Strip common Reddit quote and list markers from the start of lines.
    text = re.sub(r"(?m)^\s*>\s?", "", text)
    text = re.sub(r"(?m)^\s*[-*+]\s+", "", text)
    # Normalize repeated whitespace while keeping paragraph breaks.
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return _normalize_reddit_user_mentions(text.strip())


def _normalize_source_rule(rule: dict | None) -> dict[str, str | int]:
    rule = rule or {}
    rule_type = str(rule.get("type") or rule.get("source_type") or "url").strip().lower() or "url"
    value = str(
        rule.get("value")
        or rule.get("url")
        or rule.get("source_value")
        or rule.get("description")
        or ""
    ).strip()
    try:
        lookback_days = max(1, int(rule.get("lookback_days", 7)))
    except Exception:
        lookback_days = 7
    selection_strategy = str(rule.get("selection_strategy") or rule.get("strategy") or "latest").strip().lower() or "latest"
    segment_type = str(rule.get("segment_type") or "").strip()
    return {
        "type": rule_type,
        "value": value,
        "lookback_days": lookback_days,
        "selection_strategy": selection_strategy,
        "segment_type": segment_type,
        "favourite": bool(rule.get("favourite", False)),
    }

SOURCE_REQUIRED_SEGMENT_TYPES = {"reddit_post", "reddit_storytelling", "youtube", "jokes"}

_MAX_BRIEFING_SOURCES = 10


def _briefing_intro_line(show_name: str, segment_type: str) -> str:
    """Return a date-stamped intro sentence for briefing segment types."""
    now = station_now()
    day_name = now.strftime("%A")
    month_name = now.strftime("%B")
    day = now.day
    suffix = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    date_str = f"{day_name} {month_name} {day}{suffix} {now.year}"
    return f"Welcome to your {show_name} for {date_str}.\n\n"
_MAX_BRIEFING_CHARS = 12000
_FAV_YT_TRANSCRIPT_LIMIT = 3   # max favourite YT channels that get full transcript fetch
_FAV_ITEM_COUNT = 5
_NONFAV_ITEM_COUNT = 2


def _fetch_all_sources_for_briefing(show, show_id: str) -> tuple[str, str]:
    """Batch-fetch source material from ALL research_sources for a briefing show.

    Favourites get transcript-level detail (YouTube) or more items (Reddit/RSS).
    Non-favourites get titles only (fast flat-playlist / listing fetch).
    Returns (combined_source_material, show_name).
    """
    raw_rules = list(getattr(show, "source_rules", []) or [])
    rules = [_normalize_source_rule(r) for r in raw_rules if isinstance(r, dict)]
    rules = [r for r in rules if r.get("value")]

    # Sort: favourites first, then by type (reddit/rss cheapest last)
    type_order = {"youtube_channel": 0, "youtube_playlist": 0, "reddit_subreddit": 1, "rss_feed": 2}

    def _rule_sort_key(r: dict) -> tuple:
        return (0 if r.get("favourite") else 1, type_order.get(str(r["type"]), 3))

    rules.sort(key=_rule_sort_key)
    rules = rules[:_MAX_BRIEFING_SOURCES]

    sections: list[str] = []
    fav_yt_fetched = 0

    for rule in rules:
        src_type = str(rule["type"])
        src_value = str(rule["value"])
        is_fav = bool(rule.get("favourite"))
        lookback = int(rule.get("lookback_days", 1))

        try:
            if src_type in {"youtube_channel", "youtube_playlist"}:
                if is_fav and fav_yt_fetched < _FAV_YT_TRANSCRIPT_LIMIT:
                    # Full transcript for favourite channels
                    try:
                        selected_url = _select_youtube_video_url_from_collection(
                            src_value, lookback_days=lookback, selection_strategy="latest"
                        )
                        ctx = _fetch_youtube_context(selected_url)
                        if ctx and ctx.source_material:
                            channel_name = ctx.channel or src_value
                            sections.append(
                                f"[YouTube — {channel_name}]\n"
                                f"Video: {ctx.title}\n"
                                f"{ctx.source_material[:3000]}"
                            )
                            fav_yt_fetched += 1
                            continue
                    except Exception as exc:
                        log(f"  Briefing: full YT fetch failed for {src_value}: {exc}")
                # Fallback / non-favourite: titles only via flat-playlist
                try:
                    source_url = _youtube_collection_url(_normalize_youtube_source(src_value))
                    meta = _run_yt_dlp(
                        ["--flat-playlist", "--dump-single-json", "--skip-download",
                         "--playlist-end", str(_FAV_ITEM_COUNT if is_fav else _NONFAV_ITEM_COUNT),
                         source_url],
                        timeout=45,
                    )
                    if meta.returncode == 0 and meta.stdout.strip():
                        payload = json.loads(meta.stdout)
                        entries = payload.get("entries", [])
                        channel_name = payload.get("channel") or payload.get("uploader") or src_value
                        titles = [
                            _clean_text_block(e.get("title", ""))
                            for e in entries
                            if isinstance(e, dict) and e.get("title")
                        ]
                        if titles:
                            sections.append(
                                f"[YouTube — {channel_name}]\n"
                                + "\n".join(f"  - {t}" for t in titles)
                            )
                except Exception as exc:
                    log(f"  Briefing: flat-playlist failed for {src_value}: {exc}")

            elif src_type in {"reddit_subreddit", "reddit"}:
                _, subreddit = _normalize_reddit_source(src_value)
                try:
                    hot: list[dict] | None = None
                    if _reddit_source_mode() != "arctic_shift":
                        try:
                            url = f"{_reddit_listing_base()}/r/{subreddit}/hot.json?limit=12"
                            payload = json.loads(_fetch_url_reddit(url, timeout=10).decode("utf-8", errors="ignore"))
                            hot = [(c or {}).get("data", {}) for c in payload.get("data", {}).get("children", [])]
                        except Exception as exc:
                            log(f"  Briefing: Reddit hot listing failed for r/{subreddit}; trying Arctic Shift: {exc}")
                    if hot is None:
                        hot = _arctic_hot_posts(subreddit, 12)
                    posts = []
                    for data in hot:
                        if data.get("stickied") or data.get("over_18"):
                            continue
                        title = _clean_text_block(data.get("title", ""))
                        if title:
                            posts.append(title)
                        if len(posts) >= (_FAV_ITEM_COUNT if is_fav else _NONFAV_ITEM_COUNT):
                            break
                    if posts:
                        sections.append(
                            f"[Reddit — r/{subreddit}]\n"
                            + "\n".join(f"  - {p}" for p in posts)
                        )
                except Exception as exc:
                    log(f"  Briefing: Reddit listing failed for r/{subreddit}: {exc}")

            elif src_type == "rss_feed":
                items = _fetch_rss_feed_items(
                    src_value,
                    lookback_days=lookback,
                    max_items=_FAV_ITEM_COUNT if is_fav else _NONFAV_ITEM_COUNT,
                )
                if items:
                    lines = [f"[RSS — {src_value}]"]
                    for item in items:
                        lines.append(f"  - {item['title']}")
                        if item["summary"]:
                            lines.append(f"    {item['summary'][:200]}")
                    sections.append("\n".join(lines))

        except Exception as exc:
            log(f"  Briefing: source fetch error [{src_type}] {src_value}: {exc}")

    combined = "\n\n".join(sections) if sections else "[No source material available]"

    # Trim to budget: drop trailing sections first (non-favourites already at end)
    while len(combined) > _MAX_BRIEFING_CHARS and len(sections) > 1:
        sections.pop()
        combined = "\n\n".join(sections)

    show_name = getattr(show, "name", show_id)
    return combined, show_name


def _fetch_joke_api(source_value: str, amount: int = 10) -> SourceContext | None:
    """Fetch a batch of jokes from JokeAPI and return them as a bundled SourceContext."""
    base_url = source_value.rstrip("/").rstrip("?")
    sep = "&" if "?" in base_url else "?"
    url = f"{base_url}{sep}amount={amount}&safe-mode"
    # safe-mode is intentionally NOT used — we want dark/edgy content
    url = f"{base_url}{sep}amount={amount}"
    try:
        raw = _fetch_url(url, timeout=10)
        payload = json.loads(raw.decode("utf-8", errors="ignore"))
    except Exception as exc:
        log(f"  JokeAPI fetch failed for {url}: {exc}")
        return None

    jokes_raw = payload.get("jokes") if isinstance(payload.get("jokes"), list) else [payload]
    if not jokes_raw or payload.get("error"):
        log(f"  JokeAPI returned no jokes or an error: {payload.get('message', '')}")
        return None

    parts: list[str] = []
    count = 0
    for j in jokes_raw:
        if not isinstance(j, dict):
            continue
        if j.get("type") == "twopart":
            setup = (j.get("setup") or "").strip()
            delivery = (j.get("delivery") or "").strip()
            if setup and delivery:
                parts.append("---")
                parts.append(setup)
                parts.append(delivery)
                parts.append("")
                count += 1
        elif j.get("type") == "single":
            joke_text = (j.get("joke") or "").strip()
            if joke_text:
                parts.append("---")
                parts.append(joke_text)
                parts.append("")
                count += 1

    if count == 0:
        log("  JokeAPI returned no usable jokes.")
        return None

    log(f"  JokeAPI: fetched {count} jokes from {source_value}")
    return SourceContext(
        source_type="joke_api",
        source_value=source_value,
        title=f"JokeAPI ({count} jokes)",
        topic=f"Dark Jokes",
        source_material="\n".join(parts),
    )


def load_source_context(
    source_type: str,
    source_value: str,
    lookback_days: int = 7,
    selection_strategy: str = "latest",
    used_source_keys: set[str] | None = None,
    segment_type: str = "",
) -> SourceContext | None:
    source_type = (source_type or "").strip().lower()
    source_value = (source_value or "").strip()
    if not source_type or not source_value:
        return None

    # Detect whether source_value is a specific item (thread/video) vs. a
    # collection (subreddit/channel).  Specific-item requests are explicit —
    # bypass the "already used" dedup guard that exists to prevent random
    # selection from re-picking the same source.
    _is_specific_item = False
    if source_type in {"reddit", "reddit_thread"}:
        kind, _ = _normalize_reddit_source(source_value)
        _is_specific_item = (kind == "thread")
    elif source_type in {"youtube", "youtube_video"}:
        _is_specific_item = not _is_youtube_collection_source(source_value)

    source_key = _canonical_source_key(source_type, source_value)
    if not _is_specific_item and used_source_keys and source_key and source_key in used_source_keys:
        return None
    try:
        if source_type == "joke_api":
            return _fetch_joke_api(source_value)
        if source_type in {"reddit", "reddit_thread"}:
            kind, _ = _normalize_reddit_source(source_value)
            return (
                _fetch_reddit_subreddit_context_with_strategy(
                    source_value, lookback_days, selection_strategy, used_source_keys,
                    segment_type=segment_type,
                )
                if kind == "subreddit"
                else _fetch_reddit_thread_context(source_value)
            )
        if source_type == "reddit_subreddit":
            return _fetch_reddit_subreddit_context_with_strategy(
                source_value, lookback_days, selection_strategy, used_source_keys,
                segment_type=segment_type,
            )
        if source_type in {"youtube", "youtube_video"}:
            if _is_youtube_collection_source(source_value):
                selected_url = _select_youtube_video_url_from_collection(source_value, lookback_days, selection_strategy, used_source_keys)
                return _fetch_youtube_context(selected_url)
            if used_source_keys and _canonical_source_key("youtube_video", source_value) in used_source_keys:
                return None
            return _fetch_youtube_context(source_value)
        if source_type in {"youtube_channel", "youtube_playlist"}:
            selected_url = _select_youtube_video_url_from_collection(source_value, lookback_days, selection_strategy, used_source_keys)
            return _fetch_youtube_context(selected_url)
        if source_type == "rss_article":
            return _fetch_rss_article_context(source_value, lookback_days, used_source_keys)
        if source_type == "rss_feed":
            items = _fetch_rss_feed_items(source_value, lookback_days=lookback_days, max_items=8)
            if not items:
                return None
            lines = [f"RSS Feed: {source_value}", ""]
            for item in items:
                lines.append(f"- {item['title']}")
                if item["summary"]:
                    lines.append(f"  {item['summary']}")
            source_material = "\n".join(lines)
            return SourceContext(
                source_type="rss_feed",
                source_value=source_value,
                title=f"RSS: {source_value}",
                topic=f"RSS feed items from {source_value}",
                source_material=source_material,
                format_instructions=(
                    "Use the RSS feed items as source material. "
                    "Report on the most significant stories. Do not read headlines verbatim."
                ),
            )
        if source_type == "url":
            if used_source_keys and _canonical_source_key("url", source_value) in used_source_keys:
                return None
            title, body = _fetch_web_source(source_value)
            if not body:
                return None
            return SourceContext(
                source_type="url",
                source_value=source_value,
                title=title or source_value,
                topic=title or source_value,
                body=body,
                source_material=f"Source URL: {source_value}\nTitle: {title or source_value}\n\n{body}",
                format_instructions=(
                    "Use the source material as reporting context. Do not read it verbatim; translate it into natural radio language."
                ),
            )
    except Exception as exc:
        log(f"Failed to load source '{source_type}' from '{source_value}': {exc}")
    return None


def _host_label(host_id: str) -> str:
    return shared_host_label(host_id, roster_lookup=get_host)


def _primary_host_assignment(show) -> dict:
    return shared_primary_host_assignment(show, roster_lookup=get_host)


def _secondary_host_assignment(show, primary: dict | None = None) -> dict | None:
    return shared_secondary_host_assignment(show, primary)


def _uses_secondary_host_dialogue(show, segment_type: str) -> bool:
    return _secondary_host_assignment(show) is not None


def _selected_guest(show) -> dict:
    env_name = os.environ.get("WRIT_GUEST_NAME", "").strip()
    if env_name:
        return {
            "name": env_name,
            "context": os.environ.get("WRIT_GUEST_CONTEXT", "").strip(),
            "tts_backend": os.environ.get("WRIT_GUEST_TTS_BACKEND", "kokoro"),
            "voice_kokoro": os.environ.get("WRIT_GUEST_VOICE_KOKORO", "af_bella"),
            "voice_minimax": os.environ.get("WRIT_GUEST_VOICE_MINIMAX", "Wise_Woman"),
            "voice_google": os.environ.get("WRIT_GUEST_VOICE_GOOGLE", "Puck"),
        }
    if getattr(show, "guests", None):
        guest = random.choice(show.guests)
        return {
            "name": guest.get("name", "a guest from the station orbit"),
            "context": guest.get("expertise", ""),
            "tts_backend": guest.get("tts_backend", "kokoro"),
            "voice_kokoro": guest.get("voice_kokoro", "af_bella"),
            "voice_minimax": guest.get("voice_minimax", "Wise_Woman"),
            "voice_google": guest.get("voice_google", "Puck"),
        }
    return random.choice(INTERVIEW_GUESTS)


def _voice_for_assignment(assignment: dict | None, backend: str, fallback: str) -> str:
    role = "guest" if fallback == default_voice_for_backend(backend, "guest") else "host"
    return shared_assignment_voice(assignment, backend, role=role, roster_lookup=get_host) or fallback


def _pace_wpm_for_assignment(assignment: dict | None, backend: str = "kokoro", fallback_wpm: int = 130) -> int:
    return shared_assignment_wpm(assignment, backend, fallback_wpm=fallback_wpm, roster_lookup=get_host)


def _voice_plan(show, segment_type: str, backend: str) -> tuple[dict[str, str], dict[str, str]]:
    primary = _primary_host_assignment(show)
    secondary = _secondary_host_assignment(show, primary)
    primary_voice = _voice_for_assignment(
        primary,
        backend,
        default_voice_for_backend(backend, "host"),
    )

    override = os.environ.get("WRIT_HOST_VOICE", "").strip()
    if override:
        primary_voice = override

    labels = {"primary_host_name": _host_label(primary.get("id", show.host))}
    voices = {
        "host": primary_voice,
        "host_speed": _kokoro_speed_from_wpm(_pace_wpm_for_assignment(primary, backend)),
        "host_wpm": _pace_wpm_for_assignment(primary, backend),
    }

    if _uses_secondary_host_dialogue(show, segment_type):
        secondary_voice = _voice_for_assignment(
            secondary,
            backend,
            default_voice_for_backend(backend, "guest"),
        )
        secondary_name = None
        if secondary:
            if secondary.get("id") != primary.get("id"):
                secondary_name = _host_label(secondary.get("id"))
            elif secondary.get("role") in {"guest", "call-in"}:
                secondary_name = "a guest voice from the station orbit"
        labels["secondary_host_name"] = secondary_name or "a trusted second voice from the station"
        voices["guest"] = secondary_voice
        voices["guest_speed"] = _kokoro_speed_from_wpm(_pace_wpm_for_assignment(secondary, backend))
        voices["guest_wpm"] = _pace_wpm_for_assignment(secondary, backend)
        return labels, voices

    if segment_type == "interview":
        guest = _selected_guest(show)
        labels["guest_name"] = guest.get("name", "a guest from the station orbit")
        if guest.get("context"):
            labels["guest_context"] = guest["context"]
        voices["guest"] = _voice_for_assignment(
            guest,
            backend,
            default_voice_for_backend(backend, "guest"),
        )
        voices["guest_speed"] = _kokoro_speed_from_wpm(_pace_wpm_for_assignment(guest, backend))
        voices["guest_wpm"] = _pace_wpm_for_assignment(guest, backend)
        return labels, voices

    return labels, voices


def _two_host_prompt_prefix(show, segment_type: str, speaker_labels: dict[str, str], source_context: SourceContext | None = None) -> str:
    primary_name = speaker_labels.get("primary_host_name", "the primary host")
    secondary_name = speaker_labels.get("secondary_host_name", "the co-host")
    instructions = [
        f"Write this as a two-host radio conversation between {primary_name} and {secondary_name}.",
        "Format every spoken line with HOST_A: or HOST_B: markers.",
        "Give both hosts distinct reactions, questions, and points of emphasis.",
        "Keep the segment's original purpose, structure, and factual grounding intact.",
        "Do not collapse the script back into a monologue.",
    ]
    if segment_type == "reddit_storytelling":
        instructions.append(
            "Stay close to the original Reddit post, but let the two hosts share the narration and reaction instead of reading it as a single uninterrupted monologue."
        )
    elif segment_type == "youtube":
        instructions.append(
            "Treat the source video as material the hosts are unpacking together, not raw audio to replay verbatim."
        )
    elif segment_type == "station_id":
        instructions.append(
            "Use exactly two very short lines, one from each host, totaling roughly 18-28 words."
        )
        instructions.append(
            "Keep the exchange extremely tight and on-air friendly so it still works as a station ID."
        )
    elif segment_type in {"show_intro", "show_outro"}:
        instructions.append(
            "Use a concise back-and-forth with one to three short turns per host, not a long conversation."
        )
    elif source_context and source_context.source_type == "reddit":
        instructions.append(
            "Let the hosts react differently to the post and comments, and build toward a shared view."
        )
    return "\n".join(instructions)


def _fallback_two_host_script(
    show, segment_type: str, speaker_labels: dict[str, str], station_name: str | None = None
) -> str | None:
    primary_name = speaker_labels.get("primary_host_name", _host_label(show.host))
    secondary_name = speaker_labels.get("secondary_host_name", "the co-host")
    station_name = station_name or resolve_station_name()
    if segment_type == "station_id":
        return (
            f"HOST_A: This is {station_name}, with {show.name}.\n\n"
            f"HOST_B: {primary_name} and {secondary_name}, still on the line."
        )
    return None


def _slugify_topic(value: str, max_len: int = 30) -> str:
    slug = (value or "").strip().lower()[:max_len]
    slug = re.sub(r"[^a-z0-9]+", "_", slug)
    slug = "_".join(filter(None, slug.split("_")))
    return slug or "segment"


# Phonon performs no cues and reads every word, so a stage direction goes out aloud (2026-11-02).
PHONON_SPOKEN_ONLY = (
    "Write only the words that are spoken aloud: this voice reads every word it is given. "
    "No stage directions, sound effects or descriptions of what anyone is doing, "
    "whether in brackets, in asterisks or as plain sentences. No cues such as [pause] or (sighs)."
)


def _minimax_performance_instructions(segment_type: str) -> str:
    # Ask for generic bracket cues, never MiniMax-native markup. preprocess_for_tts
    # translates these per backend at render time, which keeps the saved script
    # playable by whichever backend ends up speaking it — MiniMax renders fail often
    # enough that scripts containing raw "<#0.5#>" got read aloud by the Kokoro
    # fallback as "number zero point five number".
    instructions = [
        "When it helps the performance, use short production cues sparingly at natural emotional beats.",
        "Allowed cues, written exactly like this in square brackets:",
        "[pause] [laugh] [chuckle] [sigh] [cough] [gasp] [breath] [groan]",
        "[exhale] [inhale] [hum] [yawn] [sniff]",
        "Do not stack cues or overuse them. Do not invent cues not in this list.",
        "Do not use any other markup, symbols, or timing syntax.",
    ]
    if segment_type in {"panel", "interview", "reddit_post", "reddit_storytelling", "youtube"}:
        instructions.append("Place tags inline within a speaker's line, not as standalone lines.")
    return "\n".join(instructions)


def _google_performance_instructions(segment_type: str) -> str:
    instructions = [
        "When it helps the performance, use short inline acting notes sparingly at natural emotional beats.",
        "Allowed notes (place inline within a sentence, not on a line by themselves):",
        "(laughs) (chuckle) (sighs) (gasps) (exhales) (inhales) (clears throat)",
        "(groans) (hums) (yawns) (sniffs) (whispers)",
        "Do not overuse. Do not invent notes not in this list.",
    ]
    if segment_type in {"panel", "interview"}:
        instructions.append("In dialogue, place acting notes inside a speaker's line.")
    return "\n".join(instructions)


def build_generation_prompt(
    show,
    segment_type: str,
    topic: str,
    speaker_labels: dict[str, str],
    backend: str = "kokoro",
    station_name: str | None = None,
    source_context: SourceContext | None = None,
    word_targets: tuple[int, int] | None = None,
) -> str:
    """Build the full prompt for content generation."""
    station_name = station_name or resolve_station_name()
    show_context = {
        "show_name": show.name,
        "show_description": show.description,
        "segment_type": segment_type,
        "station_name": station_name,
    }
    primary = _primary_host_assignment(show)
    base = build_host_prompt(primary.get("id", show.host), show_context)

    min_words, max_words = word_targets or resolve_word_targets(
        segment_type, show=show, source_context=source_context, backend=backend
    )
    config = get_segment_type_definition(segment_type)
    prompt_template = config.get("prompt_template", DEFAULT_SEGMENT_TYPES["deep_dive"]["prompt_template"])

    special_context = {
        "show_name": show.name,
        "show_description": show.description,
        "station_name": station_name,
        "primary_host_name": speaker_labels.get("primary_host_name", _host_label(show.host)),
        "secondary_host_name": speaker_labels.get("secondary_host_name", "a second voice"),
        "guest_name": speaker_labels.get("guest_name", "a guest from the station orbit"),
        "guest_context": speaker_labels.get("guest_context", ""),
        "headlines": "",
        "source_title": source_context.title if source_context else "",
        "source_subreddit": f"r/{source_context.subreddit}" if source_context and source_context.subreddit else "",
        "source_instructions": source_context.format_instructions if source_context else "",
    }

    if source_context and source_context.source_type in {"reddit", "youtube"}:
        topic = source_context.title or topic

    if segment_type == "news_analysis":
        headlines = fetch_headlines()
        special_context["headlines"] = (
            format_headlines(headlines)
            if headlines else
            "No headlines available - discuss the nature of news itself."
        )
    elif segment_type == "interview":
        guest_context = speaker_labels.get("guest_context")
        if guest_context:
            topic = f"{topic} (Guest context: {guest_context})"

    try:
        prompt_template = prompt_template.format(**special_context)
    except KeyError as exc:
        missing = exc.args[0]
        log(f"Segment template '{segment_type}' referenced missing variable '{missing}'")

    if (
        segment_type == "reddit_post"
        and source_context
        and source_context.source_type == "reddit"
        and not source_context.comments
    ):
        # Asked for comments it was not given, the model writes its own: on
        # 2026-12-28 it aired a quote from a user who does not exist.
        prompt_template = "\n".join(
            line for line in prompt_template.splitlines()
            if not re.search(r"comments|community reaction", line, re.IGNORECASE)
        ) + (
            "\nNo comments from this thread are available. Do not mention, quote or describe any "
            "comment, reply, other user or community reaction. Keep what the post says apart from "
            "the host's own interpretation."
        )

    if _uses_secondary_host_dialogue(show, segment_type):
        prompt_template = (
            f"{_two_host_prompt_prefix(show, segment_type, special_context, source_context)}\n\n"
            f"{prompt_template}"
        )

    # Length reminder. Long-form segments need pushing up to the minimum; short
    # ones (briefings) need holding down to the maximum, so state both bounds and
    # emphasise whichever direction this segment type actually drifts.
    wpm = segment_effective_wpm(show, segment_type, backend)
    mins_lo = min_words / wpm
    mins_hi = max_words / wpm
    if min_words >= 500:
        length_reminder = (
            f"\n\nLENGTH REQUIREMENT: Write between {min_words} and {max_words} words "
            f"(about {mins_lo:.0f}-{mins_hi:.0f} minutes of spoken audio). "
            f"Do not summarise, do not wrap up early. "
            f"Keep developing ideas, adding examples, and exploring tangents until you have "
            f"reached at least {min_words} words. "
            f"A response under {min_words} words is incomplete and will be rejected."
        )
    else:
        length_reminder = (
            f"\n\nLENGTH REQUIREMENT: Write between {min_words} and {max_words} words "
            f"(about {mins_lo:.1f}-{mins_hi:.1f} minutes of spoken audio). "
            f"This is a tight segment — cover the material and stop. "
            f"Do not pad, do not repeat yourself, and do not exceed {max_words} words. "
            f"A response over {max_words} words will be cut short on air."
        )
    _backend_lower = (backend or "").strip().lower()
    if _backend_lower in {"minimax", "breeze", "qwen"}:
        length_reminder += f"\n\n{_minimax_performance_instructions(segment_type)}"
    elif _backend_lower == "phonon":
        length_reminder += f"\n\n{PHONON_SPOKEN_ONLY}"
    elif _backend_lower == "google":
        length_reminder += f"\n\n{_google_performance_instructions(segment_type)}"

    source_block = ""
    if source_context and source_context.source_material:
        if source_context.source_type == "reddit" and segment_type == "reddit_storytelling":
            original_post = source_context.source_material.split("\n\nSelected comments:", 1)[0].strip()
            source_block = (
                f"\n\nSOURCE TYPE: {source_context.source_type}\n"
                f"SOURCE VALUE: {source_context.source_value}\n"
                f"SOURCE MATERIAL:\n{original_post}\n"
                f"\nSOURCE-SPECIFIC INSTRUCTIONS:\nRead the post closely. Do not summarize or discuss comments.\n"
            )
        elif source_context.source_type == "youtube" and segment_type == "youtube":
            source_block = (
                f"\n\nSOURCE TYPE: {source_context.source_type}\n"
                f"SOURCE VALUE: {source_context.source_value}\n"
                f"SOURCE MATERIAL:\n{source_context.source_material}\n"
                f"\nSOURCE-SPECIFIC INSTRUCTIONS:\nUse the transcript and audio-derived notes as primary evidence. "
                f"If the transcript is thin, lean on the title, description, and channel metadata. "
                f"Do not invent facts that are not supported by the source.\n"
            )
        else:
            source_block = (
                f"\n\nSOURCE TYPE: {source_context.source_type}\n"
                f"SOURCE VALUE: {source_context.source_value}\n"
                f"SOURCE MATERIAL:\n{source_context.source_material}\n"
            )
            if source_context.format_instructions:
                source_block += f"\nSOURCE-SPECIFIC INSTRUCTIONS:\n{source_context.format_instructions}\n"

    if segment_type == "station_id":
        prompt = f"""{base}

SEGMENT: {segment_type}
TARGET LENGTH: {min_words}-{max_words} words

{prompt_template}{source_block}{length_reminder}"""
    elif topic:
        prompt = f"""{base}

SEGMENT: {segment_type}
TOPIC: {topic}
TARGET LENGTH: {min_words}-{max_words} words

{prompt_template}{source_block}{length_reminder}"""
    else:
        prompt = f"""{base}

SEGMENT: {segment_type}
TARGET LENGTH: {min_words}-{max_words} words

{prompt_template}{source_block}{length_reminder}"""

    return prompt


def run_generation(
    prompt: str,
    segment_type: str,
    word_targets: tuple[int, int] | None = None,
) -> str | None:
    """Run LLM to generate the script."""
    min_words, max_words = word_targets or segment_word_targets(segment_type)
    timeout = 120 if max_words < 200 else 300
    min_acceptable = int(min_words * 0.8)
    temperature = 0.8
    num_predict = 8192
    multi_host_prompt = "HOST_A:" in prompt or "HOST_B:" in prompt

    if segment_type in {"station_id", "show_intro", "show_outro"}:
        timeout = min(timeout, 60)
    if segment_type == "station_id":
        temperature = 0.25 if multi_host_prompt else 0.15
        num_predict = 160 if multi_host_prompt else 96
    elif segment_type in {"show_intro", "show_outro"}:
        temperature = 0.4 if multi_host_prompt else 0.35
        num_predict = 384 if multi_host_prompt else 256

    script = run_claude(
        prompt,
        timeout=timeout,
        temperature=temperature,
        num_predict=num_predict,
    )
    if not script:
        return None

    # If the model undershoots the nominal minimum, try one corrective pass
    # before falling back to the looser 80% acceptance floor.
    word_count = len(script.split())
    if word_count < min_words:
        repaired_prompt = f"""{prompt}

The draft below is too short for this segment.
Target length: {min_words}-{max_words} words.
Current length: {word_count} words.

Revise the full script so it reaches at least {min_words} words.
Preserve the same topic, structure, tone, and voice.
Do not add commentary about the revision.
Do not summarize the draft.
Output ONLY the revised spoken text.

CURRENT DRAFT:
{script}
"""
        repaired_script = run_claude(
            repaired_prompt,
            timeout=timeout,
            temperature=max(0.35, temperature - 0.15),
            num_predict=num_predict,
        )
        if repaired_script:
            repaired_word_count = len(repaired_script.split())
            if repaired_word_count > word_count:
                log(
                    "Script expanded from "
                    f"{word_count} to {repaired_word_count} words "
                    f"(target {min_words}-{max_words})"
                )
                script = repaired_script
                word_count = repaired_word_count

    # If the model overshoots badly, condense once rather than let an over-long
    # script go to air. Tolerate 10% over — trimming costs more than it gains.
    max_acceptable = int(max_words * 1.10)
    if word_count > max_acceptable:
        condense_prompt = f"""{prompt}

The draft below is too long for this segment.
Target length: {min_words}-{max_words} words.
Current length: {word_count} words.

Cut it down to at most {max_words} words.
Keep every distinct topic and the opening and closing lines.
Tighten the wording and drop repetition, asides, and filler — do not drop whole topics.
Preserve the same speaker markers, structure, tone, and voice.
Do not add commentary about the revision.
Output ONLY the revised spoken text.

CURRENT DRAFT:
{script}
"""
        condensed = run_claude(
            condense_prompt,
            timeout=timeout,
            temperature=max(0.3, temperature - 0.2),
            num_predict=num_predict,
        )
        if condensed:
            condensed_word_count = len(condensed.split())
            if min_acceptable <= condensed_word_count < word_count:
                log(
                    "Script condensed from "
                    f"{word_count} to {condensed_word_count} words "
                    f"(target {min_words}-{max_words})"
                )
                script = condensed
                word_count = condensed_word_count
        if word_count > max_acceptable:
            log(
                f"Script still long: {word_count} words "
                f"(target {min_words}-{max_words}) — airing as-is"
            )

    # Quality gate: keep the existing 80% floor, but reject anything too short
    # before it reaches TTS.
    if word_count < min_acceptable:
        log(f"Script too short: {word_count} words (need {min_acceptable}+, target {min_words}-{max_words})")
        return None

    return script


# =============================================================================
# TTS RENDERING
# =============================================================================


from station.kokoro.tts import render_speech as _kokoro_render_speech
_DIALOGUE_MARKER_PATTERN = (
    r"((?:HOST|GUEST|HOST_A|HOST_B|HOSTA|HOSTB|[A-Z][A-Z\s.]+)"
    r"(?:\s*\([^)]+\))?:)"
)
_DIALOGUE_SPEAKER_PATTERN = re.compile(
    r"^(?P<speaker>(?:HOST|GUEST|HOST_A|HOST_B|HOSTA|HOSTB|[A-Z][A-Z\s.]+))"
    r"(?:\s*\([^)]+\))?:$"
)


def _normalize_dialogue_speaker(marker: str) -> str | None:
    match = _DIALOGUE_SPEAKER_PATTERN.match((marker or "").strip())
    if not match:
        return None
    return match.group("speaker").strip()


def _kokoro_speed_from_wpm(wpm: int | float | None, baseline_wpm: float = 130.0) -> float:
    try:
        value = float(wpm)
    except (TypeError, ValueError):
        value = baseline_wpm
    if value <= 0:
        value = baseline_wpm
    return max(0.75, min(1.35, value / baseline_wpm))

def _canonical_dialogue_script(script: str, speaker_labels: dict[str, str] | None) -> str:
    """Rewrite speaker labels that use the hosts' names as HOST_A / HOST_B.

    The prompt asks for HOST_A:/HOST_B:, but Gemma 4 writes the names it was given ("ROOT:",
    "SUDO:"). Those still split into turns, but the voice map only knows the HOST labels, so every
    turn fell back to the host voice: both hosts were read by one voice (sysadmin, 2026-10-19/20)."""
    labels = speaker_labels or {}
    key = lambda v: re.sub(r"[^a-z0-9]", "", str(v or "").lower())
    names = {key(labels.get("primary_host_name")): "HOST_A", key(labels.get("secondary_host_name")): "HOST_B"}
    names.pop("", None)
    if not names:
        return script

    def swap(m: re.Match) -> str:
        role = names.get(key(m.group("name")))
        return f"{m.group('lead')}{role}{m.group('rest')}" if role else m.group(0)

    return re.sub(r"(?m)^(?P<lead>\s*)(?P<name>[A-Za-z][A-Za-z0-9 _.'-]{0,40}?)(?P<rest>\s*(?:\([^)]*\))?:)",
                  swap, script)


def _parse_dialogue_parts(script: str) -> list[tuple[str, str]]:
    segments = re.split(_DIALOGUE_MARKER_PATTERN, script)
    parts: list[tuple[str, str]] = []
    current_speaker = None
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        normalized = _normalize_dialogue_speaker(seg)
        if normalized:
            current_speaker = normalized
        elif current_speaker:
            parts.append((current_speaker, seg))
        else:
            parts.append(("HOST", seg))
    return parts


def _split_tts_text(text: str, max_chars: int = 900) -> list[str]:
    text = text.strip()
    if not text:
        return []
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    current = ""

    def flush_current():
        nonlocal current
        if current.strip():
            chunks.append(current.strip())
        current = ""

    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            flush_current()
            sentences = re.split(r"(?<=[.!?])\s+", paragraph)
            sent_buf = ""
            for sentence in sentences:
                sentence = sentence.strip()
                if not sentence:
                    continue
                candidate = f"{sent_buf} {sentence}".strip() if sent_buf else sentence
                if len(candidate) <= max_chars:
                    sent_buf = candidate
                else:
                    if sent_buf:
                        chunks.append(sent_buf)
                        sent_buf = ""
                    if len(sentence) <= max_chars:
                        sent_buf = sentence
                    else:
                        for i in range(0, len(sentence), max_chars):
                            chunks.append(sentence[i:i + max_chars].strip())
            if sent_buf:
                chunks.append(sent_buf)
            continue

        candidate = f"{current}\n\n{paragraph}".strip() if current else paragraph
        if len(candidate) <= max_chars:
            current = candidate
        else:
            flush_current()
            current = paragraph

    flush_current()
    return [c for c in chunks if c.strip()]


def _local_render_speech(backend: str, text: str, output_path: Path, *, voice: str, speed: float = 1.0) -> bool | None:
    """One chunk through a 24 kHz WAV backend: crouch-tts (breeze, qwen, phonon) or Kokoro.

    Every backend that reaches the shared chunk/gap/concat paths comes through here, so an unknown
    name fails loudly instead of quietly rendering with Kokoro. None means crouch-tts found
    nothing speakable in the chunk; the chunk loops skip it rather than fail the segment."""
    if backend in MAC_TTS_BACKENDS:
        from station.mac_tts import generate_speech as mac_generate_speech
        return mac_generate_speech(text, output_path, voice, model=backend)
    if backend == "kokoro":
        return _kokoro_render_speech(text, output_path, voice=voice, speed=speed)
    log(f"  Unknown TTS backend {backend!r}: refusing to render")
    return False


def render_single_voice(
    script: str,
    output_path: Path,
    voice: str,
    backend: str = "kokoro",
    speed: float = 1.0,
    wpm: int | None = None,
) -> bool:
    """Render a single-voice script to audio."""
    if len(script) > 1400 or "\n\n" in script:
        return render_single_voice_chunked(
            script,
            output_path,
            voice,
            backend=backend,
            speed=speed,
            wpm=wpm,
        )

    if backend == "minimax":
        try:
            from station.minimax_tts import generate_speech
        except Exception as e:
            log(f"  MiniMax import error: {e}")
            return False
        log(f"  Rendering single MiniMax voice '{voice}' to {output_path.name}...")
        try:
            success = generate_speech(script, output_path, voice_id=voice)
            if success:
                log("  Finished MiniMax render.")
            return success
        except Exception as e:
            log(f"  MiniMax rendering error: {e}")
            return False
    if backend == "google":
        try:
            from google_tts import generate_speech
        except Exception as e:
            log(f"  Google TTS import error: {e}")
            return False
        log(f"  Rendering single Google voice '{voice}' to {output_path.name}...")
        try:
            success = generate_speech(
                script,
                output_path,
                voice_id=voice,
                wpm=wpm or int(round(130 * speed)),
            )
            if success:
                log("  Finished Google render.")
            return success
        except Exception as e:
            log(f"  Google rendering error: {e}")
            return False

    log(f"  Rendering single voice '{voice}' to {output_path.name}...")
    success = _local_render_speech(backend, script, output_path, voice=voice, speed=speed)
    if success:
        log(f"  Finished rendering.")
    return success


def render_single_voice_chunked(
    script: str,
    output_path: Path,
    voice: str,
    backend: str = "kokoro",
    speed: float = 1.0,
    wpm: int | None = None,
) -> bool:
    """Render a long single-voice script in smaller pieces."""
    if backend == "minimax":
        try:
            from station.minimax_tts import generate_speech
        except Exception as e:
            log(f"  MiniMax import error: {e}")
            return False

        parts = _split_tts_text(script)
        if not parts:
            return False

        log(f"  Rendering {len(parts)} MiniMax text chunks to {output_path.name}...")
        try:
            with tempfile.TemporaryDirectory(prefix="writ_minimax_single_") as tmpdir:
                tmp = Path(tmpdir)
                concat_entries: list[Path] = []
                silence_path = tmp / "gap.mp3"
                silence_cmd = [
                    "ffmpeg", "-y",
                    "-f", "lavfi",
                    "-i", "anullsrc=r=32000:cl=mono",
                    "-t", "0.25",
                    "-q:a", "9",
                    str(silence_path),
                ]
                silence_proc = subprocess.run(silence_cmd, capture_output=True, text=True)
                if silence_proc.returncode != 0:
                    log(f"  Failed to create MiniMax silence gap: {(silence_proc.stderr or '').strip()[:200]}")
                    return False

                rendered_parts = 0
                for i, part in enumerate(parts):
                    text = preprocess_for_tts(part, backend=backend)
                    if not text.strip():
                        continue
                    if rendered_parts > 0:
                        concat_entries.append(silence_path)
                    segment_path = tmp / f"segment_{i:03d}.mp3"
                    success = generate_speech(
                        text,
                        segment_path,
                        voice_id=voice,
                        speed=speed,
                    )
                    if not success or not segment_path.exists():
                        log(f"  MiniMax rendering failed for chunk {i + 1}")
                        return False
                    concat_entries.append(segment_path)
                    rendered_parts += 1

                if not concat_entries:
                    log("  No MiniMax chunks rendered")
                    return False

                concat_list = tmp / "concat.txt"
                concat_list.write_text(
                    "".join(f"file '{path.as_posix()}'\n" for path in concat_entries),
                    encoding="utf-8",
                )
                concat_cmd = [
                    "ffmpeg", "-y",
                    "-f", "concat",
                    "-safe", "0",
                    "-i", str(concat_list),
                    "-c", "copy",
                    str(output_path),
                ]
                concat_proc = subprocess.run(concat_cmd, capture_output=True, text=True)
                if concat_proc.returncode != 0:
                    log(f"  MiniMax concat failed: {(concat_proc.stderr or '').strip()[:200]}")
                    return False
                log(f"  Finished rendering {rendered_parts} MiniMax chunks.")
                return True
        except Exception as e:
            log(f"  MiniMax chunked rendering error: {e}")
            return False

    if backend == "google":
        try:
            from google_tts import generate_speech
        except Exception as e:
            log(f"  Google TTS import error: {e}")
            return False

        parts = _split_tts_text(script)
        if not parts:
            return False

        log(f"  Rendering {len(parts)} Google text chunks to {output_path.name}...")
        try:
            with tempfile.TemporaryDirectory(prefix="writ_google_single_") as tmpdir:
                tmp = Path(tmpdir)
                concat_entries: list[Path] = []
                silence_path = tmp / "gap.wav"
                silence_cmd = [
                    "ffmpeg", "-y",
                    "-f", "lavfi",
                    "-i", "anullsrc=r=24000:cl=mono",
                    "-t", "0.25",
                    "-c:a", "pcm_s16le",
                    str(silence_path),
                ]
                silence_proc = subprocess.run(silence_cmd, capture_output=True, text=True)
                if silence_proc.returncode != 0:
                    log(f"  Failed to create Google silence gap: {(silence_proc.stderr or '').strip()[:200]}")
                    return False

                rendered_parts = 0
                chunk_wpm = wpm or int(round(130 * speed))
                for i, part in enumerate(parts):
                    text = preprocess_for_tts(part, backend=backend)
                    if not text.strip():
                        continue
                    if rendered_parts > 0:
                        concat_entries.append(silence_path)
                    segment_path = tmp / f"segment_{i:03d}.wav"
                    success = generate_speech(
                        text,
                        segment_path,
                        voice_id=voice,
                        wpm=chunk_wpm,
                    )
                    if not success or not segment_path.exists():
                        log(f"  Google rendering failed for chunk {i + 1}")
                        return False
                    concat_entries.append(segment_path)
                    rendered_parts += 1

                if not concat_entries:
                    log("  No Google chunks rendered")
                    return False

                concat_list = tmp / "concat.txt"
                concat_list.write_text(
                    "".join(f"file '{path.as_posix()}'\n" for path in concat_entries),
                    encoding="utf-8",
                )
                concat_cmd = [
                    "ffmpeg", "-y",
                    "-f", "concat",
                    "-safe", "0",
                    "-i", str(concat_list),
                    "-c", "copy",
                    str(output_path),
                ]
                concat_proc = subprocess.run(concat_cmd, capture_output=True, text=True)
                if concat_proc.returncode != 0:
                    log(f"  Google concat failed: {(concat_proc.stderr or '').strip()[:200]}")
                    return False
                log(f"  Finished rendering {rendered_parts} Google chunks.")
                return True
        except Exception as e:
            log(f"  Google chunked rendering error: {e}")
            return False

    parts = _split_tts_text(script)
    if not parts:
        return False

    log(f"  Rendering {len(parts)} {backend} text chunks to {output_path.name}...")
    try:
        with tempfile.TemporaryDirectory(prefix="writ_kokoro_single_") as tmpdir:
            tmp = Path(tmpdir)
            concat_entries: list[Path] = []
            silence_path = tmp / "gap.wav"
            silence_cmd = [
                "ffmpeg", "-y", "-f", "lavfi",
                "-i", "anullsrc=r=24000:cl=mono",
                "-t", "0.25", "-c:a", "pcm_s16le",
                str(silence_path),
            ]
            silence_proc = subprocess.run(silence_cmd, capture_output=True, text=True)
            if silence_proc.returncode != 0:
                log(f"  Failed to create silence gap: {(silence_proc.stderr or '').strip()[:200]}")
                return False

            rendered_parts = 0
            for i, part in enumerate(parts):
                text = preprocess_for_tts(part, backend=backend)
                if not text.strip():
                    continue
                segment_path = tmp / f"segment_{i:03d}.wav"
                rendered = _local_render_speech(backend, text, segment_path, voice=voice, speed=speed)
                if rendered is None:
                    # Seen on air 2026-11-18/19: a closing stage cue left as its own last chunk
                    # failed the whole segment, then the fallback, then the job.
                    log(f"  {backend} chunk {i + 1} had nothing to say; skipped")
                    continue
                if not rendered:
                    log(f"  {backend} rendering failed for chunk {i + 1}")
                    return False
                if rendered_parts > 0:
                    concat_entries.append(silence_path)
                concat_entries.append(segment_path)
                rendered_parts += 1

            if not concat_entries:
                log(f"  No {backend} chunks rendered")
                return False

            concat_list = tmp / "concat.txt"
            concat_list.write_text(
                "".join(f"file '{path.as_posix()}'\n" for path in concat_entries),
                encoding="utf-8",
            )
            concat_cmd = [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", str(concat_list), "-c", "copy", str(output_path),
            ]
            concat_proc = subprocess.run(concat_cmd, capture_output=True, text=True)
            if concat_proc.returncode != 0:
                log(f"  {backend} concat failed: {(concat_proc.stderr or '').strip()[:200]}")
                return False
            log(f"  Finished rendering {rendered_parts} {backend} chunks.")
            return True
    except Exception as e:
        log(f"  {backend} chunked rendering error: {e}")
        return False


def render_multi_voice(script: str, output_path: Path, voices: dict[str, str], backend: str = "kokoro") -> bool:
    """Render a multi-voice script (panel/interview) to audio."""
    if backend == "minimax":
        try:
            from station.minimax_tts import generate_speech
        except Exception as e:
            log(f"  MiniMax import error: {e}")
            return False

        parts = _parse_dialogue_parts(script)
        host_voice = voices.get("host", "Deep_Voice_Man")
        guest_voice = voices.get("guest", "Wise_Woman")
        host_speed = float(voices.get("host_speed", 1.0))
        guest_speed = float(voices.get("guest_speed", 1.0))
        if not parts:
            flattened = re.sub(
                r'^(?:HOST|GUEST|HOST_A|HOST_B|HOSTA|HOSTB|[A-Z][A-Z\s.]+)(?:\s*\([^)]+\))?:\s*',
                '',
                script,
                flags=re.MULTILINE,
            )
            return render_single_voice(
                flattened,
                output_path,
                host_voice,
                backend="minimax",
                speed=host_speed,
            )

        voice_map = {}
        for key in ("HOST", "HOST_A", "HOSTA"):
            voice_map[key] = host_voice
        for key in ("GUEST", "HOST_B", "HOSTB"):
            voice_map[key] = guest_voice
        speed_map = {}
        for key in ("HOST", "HOST_A", "HOSTA"):
            speed_map[key] = host_speed
        for key in ("GUEST", "HOST_B", "HOSTB"):
            speed_map[key] = guest_speed

        log(f"  Rendering {len(parts)} MiniMax dialogue segments to {output_path.name}...")
        try:
            with tempfile.TemporaryDirectory(prefix="writ_minimax_dialogue_") as tmpdir:
                tmp = Path(tmpdir)
                concat_entries: list[Path] = []
                silence_path = tmp / "gap.mp3"
                silence_cmd = [
                    "ffmpeg", "-y",
                    "-f", "lavfi",
                    "-i", "anullsrc=r=32000:cl=mono",
                    "-t", "0.3",
                    "-q:a", "9",
                    str(silence_path),
                ]
                silence_proc = subprocess.run(silence_cmd, capture_output=True, text=True)
                if silence_proc.returncode != 0:
                    log(f"  Failed to create MiniMax silence gap: {(silence_proc.stderr or '').strip()[:200]}")
                    return False

                rendered_parts = 0
                for i, (speaker, text) in enumerate(parts):
                    voice = voice_map.get(speaker, host_voice)
                    speed = speed_map.get(speaker, host_speed)
                    text = preprocess_for_tts(text, backend=backend)
                    if not text.strip():
                        continue
                    if rendered_parts > 0:
                        concat_entries.append(silence_path)
                    segment_path = tmp / f"segment_{i:03d}.mp3"
                    success = generate_speech(
                        text,
                        segment_path,
                        voice_id=voice,
                        speed=speed,
                    )
                    if not success or not segment_path.exists():
                        log(f"  MiniMax rendering failed for dialogue segment {i + 1}")
                        return False
                    concat_entries.append(segment_path)
                    rendered_parts += 1

                if not concat_entries:
                    log("  No dialogue parts rendered")
                    return False

                concat_list = tmp / "concat.txt"
                concat_list.write_text(
                    "".join(f"file '{path.as_posix()}'\n" for path in concat_entries),
                    encoding="utf-8",
                )
                concat_cmd = [
                    "ffmpeg", "-y",
                    "-f", "concat",
                    "-safe", "0",
                    "-i", str(concat_list),
                    "-c", "copy",
                    str(output_path),
                ]
                concat_proc = subprocess.run(concat_cmd, capture_output=True, text=True)
                if concat_proc.returncode != 0:
                    log(f"  MiniMax concat failed: {(concat_proc.stderr or '').strip()[:200]}")
                    return False
                log(f"  Finished rendering {rendered_parts} MiniMax dialogue segments.")
                return True
        except Exception as e:
            log(f"  MiniMax multi-voice rendering error: {e}")
            return False
    if backend == "google":
        try:
            from google_tts import generate_speech
        except Exception as e:
            log(f"  Google TTS import error: {e}")
            return False

        parts = _parse_dialogue_parts(script)
        host_voice = voices.get("host", "Kore")
        guest_voice = voices.get("guest", "Puck")
        if not parts:
            flattened = re.sub(
                r'^(?:HOST|GUEST|HOST_A|HOST_B|HOSTA|HOSTB|[A-Z][A-Z\s.]+)(?:\s*\([^)]+\))?:\s*',
                '',
                script,
                flags=re.MULTILINE,
            )
            return render_single_voice(
                flattened,
                output_path,
                host_voice,
                backend="google",
                wpm=int(voices.get("host_wpm", 130)),
            )

        voice_map = {}
        for key in ("HOST", "HOST_A", "HOSTA"):
            voice_map[key] = host_voice
        for key in ("GUEST", "HOST_B", "HOSTB"):
            voice_map[key] = guest_voice

        log(f"  Rendering {len(parts)} Google dialogue segments to {output_path.name}...")
        try:
            with tempfile.TemporaryDirectory(prefix="writ_google_dialogue_") as tmpdir:
                tmp = Path(tmpdir)
                concat_entries: list[Path] = []
                silence_path = tmp / "gap.wav"
                silence_cmd = [
                    "ffmpeg", "-y",
                    "-f", "lavfi",
                    "-i", "anullsrc=r=24000:cl=mono",
                    "-t", "0.3",
                    "-c:a", "pcm_s16le",
                    str(silence_path),
                ]
                silence_proc = subprocess.run(silence_cmd, capture_output=True, text=True)
                if silence_proc.returncode != 0:
                    log(f"  Failed to create Google silence gap: {(silence_proc.stderr or '').strip()[:200]}")
                    return False

                rendered_parts = 0
                for i, (speaker, text) in enumerate(parts):
                    voice = voice_map.get(speaker, host_voice)
                    text = preprocess_for_tts(text, backend=backend)
                    if not text.strip():
                        continue
                    if rendered_parts > 0:
                        concat_entries.append(silence_path)
                    segment_path = tmp / f"segment_{i:03d}.wav"
                    current_wpm = int(voices.get("host_wpm", 130)) if speaker in {"HOST", "HOST_A", "HOSTA"} else int(voices.get("guest_wpm", 130))
                    success = generate_speech(
                        text,
                        segment_path,
                        voice_id=voice,
                        wpm=current_wpm,
                    )
                    if not success or not segment_path.exists():
                        log(f"  Google rendering failed for dialogue segment {i + 1}")
                        return False
                    concat_entries.append(segment_path)
                    rendered_parts += 1

                if not concat_entries:
                    log("  No dialogue parts rendered")
                    return False

                concat_list = tmp / "concat.txt"
                concat_list.write_text(
                    "".join(f"file '{path.as_posix()}'\n" for path in concat_entries),
                    encoding="utf-8",
                )
                concat_cmd = [
                    "ffmpeg", "-y",
                    "-f", "concat",
                    "-safe", "0",
                    "-i", str(concat_list),
                    "-c", "copy",
                    str(output_path),
                ]
                concat_proc = subprocess.run(concat_cmd, capture_output=True, text=True)
                if concat_proc.returncode != 0:
                    log(f"  Google concat failed: {(concat_proc.stderr or '').strip()[:200]}")
                    return False
                log(f"  Finished rendering {rendered_parts} Google dialogue segments.")
                return True
        except Exception as e:
            log(f"  Google multi-voice rendering error: {e}")
            return False

    parts = _parse_dialogue_parts(script)

    host_voice = voices.get("host", "am_michael")
    host_speed = float(voices.get("host_speed", 1.0))
    if not parts:
        return render_single_voice(script, output_path, host_voice, backend=backend, speed=host_speed)

    guest_voice = voices.get("guest", "af_bella")
    guest_speed = float(voices.get("guest_speed", 1.0))
    voice_map = {}
    for key in ("HOST", "HOST_A", "HOSTA"):
        voice_map[key] = host_voice
    for key in ("GUEST", "HOST_B", "HOSTB"):
        voice_map[key] = guest_voice
    speed_map = {}
    for key in ("HOST", "HOST_A", "HOSTA"):
        speed_map[key] = host_speed
    for key in ("GUEST", "HOST_B", "HOSTB"):
        speed_map[key] = guest_speed

    log(f"  Rendering {len(parts)} {backend} dialogue segments to {output_path.name}...")
    try:
        with tempfile.TemporaryDirectory(prefix="writ_kokoro_dialogue_") as tmpdir:
            tmp = Path(tmpdir)
            concat_entries: list[Path] = []
            silence_path = tmp / "gap.wav"
            silence_cmd = [
                "ffmpeg", "-y", "-f", "lavfi",
                "-i", "anullsrc=r=24000:cl=mono",
                "-t", "0.3", "-c:a", "pcm_s16le",
                str(silence_path),
            ]
            silence_proc = subprocess.run(silence_cmd, capture_output=True, text=True)
            if silence_proc.returncode != 0:
                log(f"  Failed to create silence gap: {(silence_proc.stderr or '').strip()[:200]}")
                return False

            rendered_parts = 0
            for i, (speaker, text) in enumerate(parts):
                voice = voice_map.get(speaker, host_voice)
                speed = speed_map.get(speaker, host_speed)
                text = preprocess_for_tts(text, backend=backend)
                if not text.strip():
                    continue
                segment_path = tmp / f"segment_{i:03d}.wav"
                rendered = _local_render_speech(backend, text, segment_path, voice=voice, speed=speed)
                if rendered is None:
                    log(f"  {backend} dialogue segment {i + 1} had nothing to say; skipped")
                    continue
                if not rendered:
                    log(f"  {backend} rendering failed for dialogue segment {i + 1}")
                    return False
                if rendered_parts > 0:
                    concat_entries.append(silence_path)
                concat_entries.append(segment_path)
                rendered_parts += 1

            if not concat_entries:
                log("  No dialogue parts rendered")
                return False

            concat_list = tmp / "concat.txt"
            concat_list.write_text(
                "".join(f"file '{path.as_posix()}'\n" for path in concat_entries),
                encoding="utf-8",
            )
            concat_cmd = [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", str(concat_list), "-c", "copy", str(output_path),
            ]
            concat_proc = subprocess.run(concat_cmd, capture_output=True, text=True)
            if concat_proc.returncode != 0:
                log(f"  {backend} concat failed: {(concat_proc.stderr or '').strip()[:200]}")
                return False
            log(f"  Finished rendering {rendered_parts} {backend} dialogue segments.")
            return True
    except Exception as e:
        log(f"  {backend} multi-voice rendering error: {e}")
        return False


def get_duration(filepath: Path) -> float | None:
    """Get audio duration in seconds."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(filepath)],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0 and result.stdout.strip():
            return float(result.stdout.strip())
    except Exception:
        pass
    return None


# =============================================================================
# MAIN GENERATION PIPELINE
# =============================================================================


def generate_segment(
    show,
    segment_type: str,
    topic: str | None = None,
    source_type: str = "",
    source_value: str = "",
    source_lookback_days: int = 7,
    source_selection_strategy: str = "latest",
    source_context: SourceContext | None = None,
    used_source_keys: set[str] | None = None,
    station_name: str | None = None,
    include_topic: bool = True,
) -> Path | None:
    """Generate a single talk segment with audio."""
    station_name = station_name or resolve_station_name()
    show_id = show.show_id
    explicit_source_agnostic_types = {"station_id", "show_intro", "show_outro", "news_briefing"}
    if segment_type in explicit_source_agnostic_types:
        source_type = ""
        source_value = ""
        source_context = None
    if segment_type == "news_briefing" and source_context is None:
        source_material, _sname = _fetch_all_sources_for_briefing(show, show_id)
        source_context = SourceContext(
            source_type="news_briefing",
            source_value=show_id,
            title=show.name,
            topic=show.name,
            source_material=source_material,
            format_instructions="",
        )
    # Bundle segment types fetch multiple posts from a subreddit in one shot
    seg_def = get_segment_type_definition(segment_type)
    _bundle_n_min = int(seg_def.get("items_per_segment_min", 0))
    # A bundle chosen during source selection is used as-is rather than re-fetched.
    _have_bundle = source_context is not None and source_context.source_type == "reddit_subreddit"
    if _bundle_n_min > 1 and source_type in {"reddit_subreddit", "reddit"} and source_value and not _have_bundle:
        _bundle_n_max = max(_bundle_n_min, int(seg_def.get("items_per_segment_max", _bundle_n_min)))
        source_context = _fetch_reddit_bundle(
            source_value,
            lookback_days=source_lookback_days,
            selection_strategy=source_selection_strategy,
            used_source_keys=used_source_keys,
            n_min=_bundle_n_min,
            n_max=_bundle_n_max,
        )
    elif source_context is None:
        source_context = load_source_context(
            source_type,
            source_value,
            lookback_days=source_lookback_days,
            selection_strategy=source_selection_strategy,
            used_source_keys=used_source_keys,
            segment_type=segment_type,
        )
    if source_type and source_value and source_context is None:
        log(f"  Source '{source_type}' at '{source_value}' was unavailable or already used.")
        return None
    if source_context and used_source_keys:
        selected_key = _canonical_source_key(source_context.source_type, source_context.source_value)
        # Only block on dedup for collection-resolved sources; explicit item
        # URLs (thread, specific video) are intentional re-uses.
        _ctx_is_specific = (
            (source_context.source_type in {"reddit", "reddit_thread"} and "/comments/" in source_context.source_value)
            or (source_context.source_type in {"youtube", "youtube_video"} and not _is_youtube_collection_source(source_context.source_value))
        )
        if selected_key and selected_key in used_source_keys and not _ctx_is_specific:
            log(f"  Source '{source_context.source_type}' at '{source_context.source_value}' was already used.")
            return None
    # Second size gate. The selection filter skips thin posts before fetching, but
    # an explicitly requested thread never passes through it, and a fetched body can
    # be smaller than the listing suggested. Drop rather than pad to length.
    _min_src = _min_source_words_for(segment_type)
    if _min_src and source_context is not None:
        _have = _source_size_words(source_context, _segment_counts_comments(segment_type))
        if _have < _min_src:
            log(
                f"  Source too small for {segment_type}: {_have} usable words "
                f"(need {_min_src}+) — skipping rather than padding."
            )
            # Remember the rejection for the rest of this run; otherwise the next
            # segment's selection picks the same post and fails the same way.
            if used_source_keys is not None:
                _rejected_key = _canonical_source_key(source_context.source_type, source_context.source_value)
                if _rejected_key:
                    used_source_keys.add(_rejected_key)
            return None

    if segment_type == "reddit_storytelling":
        if not source_context or source_context.source_type != "reddit":
            log("  Reddit Storytelling requires a Reddit thread or subreddit source.")
            return None
    if segment_type == "youtube":
        if not source_context or source_context.source_type != "youtube":
            log("  YouTube segments require a YouTube source and use direct audio ingest only.")
            return None
    if segment_type == "youtube_commentary":
        if not source_context or source_context.source_type != "youtube":
            log("  YouTube Commentary requires a YouTube source.")
            return None
    if source_context and source_context.source_type in {"reddit", "youtube"}:
        topic = source_context.title or topic
    elif source_context and not topic:
        topic = source_context.topic or source_context.title
    if segment_type == "station_id":
        topic = show.name
    if not include_topic and not topic:
        topic = ""
    if topic is None:
        topic = ""

    if source_context and source_context.source_type == "reddit" and source_context.story_mode:
        segment_type = "reddit_storytelling"
    elif source_context and source_context.source_type == "reddit" and segment_type == "random":
        segment_type = "reddit_post"
    elif source_context and source_context.source_type == "youtube" and segment_type == "random":
        segment_type = "youtube"

    primary = _primary_host_assignment(show)
    backend = os.environ.get("WRIT_TTS_BACKEND", "").strip() or primary.get("tts_backend", getattr(show, "tts_backend", "") or default_tts_backend())
    # Resolved once here and passed down, so the prompt, the repair/condense gates
    # and this log all agree on the same band (source-scaled types depend on it).
    word_targets = resolve_word_targets(
        segment_type, show=show, source_context=source_context, backend=backend
    )
    min_words, max_words = word_targets
    long_async_enabled = os.environ.get("WRIT_MINIMAX_LONG_ASYNC", "").strip() == "1"
    backend_used = backend
    speaker_labels: dict[str, str] = {}
    voices: dict[str, str] = {}

    _wpm = segment_effective_wpm(show, segment_type, backend)
    log(f"=== Generating {segment_type} for {show.name} ===")
    log(f"  Topic: {topic[:80]}...")
    log(f"  Target: {min_words}-{max_words} words "
        f"(~{min_words / _wpm:.1f}-{max_words / _wpm:.1f} min at {_wpm:.0f} wpm)")
    if source_context:
        log(f"  Source: {source_context.source_type} ({source_context.title or source_context.source_value})")
        if source_context.subreddit:
            log(f"  Subreddit: r/{source_context.subreddit}")
        if source_context.story_mode:
            log("  Source mode: direct read-through")
        elif source_context.source_type == "youtube" and segment_type == "youtube":
            log("  Source mode: direct audio ingest")
            log(f"  Channel: {source_context.channel or 'unknown'}")
            if source_context.duration_seconds:
                log(f"  Duration: {int(source_context.duration_seconds)}s")
            if source_context.audio_path:
                log(f"  Cached audio: {source_context.audio_path}")
        elif source_context.source_type == "youtube" and segment_type == "youtube_commentary":
            log("  Source mode: LLM analysis of YouTube content")
            log(f"  Channel: {source_context.channel or 'unknown'}")

    script = None
    if source_context and source_context.source_type == "youtube" and segment_type == "youtube":
        if not source_context.audio_path:
            log("  YouTube source has no cached audio file; cannot ingest.")
            return None

        log("  Using direct YouTube audio ingest; skipping LLM and TTS.")
        source_audio = Path(source_context.audio_path)
        if not source_audio.exists():
            log(f"  Cached audio file missing: {source_audio}")
            return None

        show_dir = OUTPUT_DIR / show_id
        show_dir.mkdir(parents=True, exist_ok=True)

        timestamp = station_now().strftime("%Y%m%d_%H%M%S")
        topic_slug = _slugify_topic(topic)

        output_path = show_dir / f"{segment_type}_{topic_slug}_{timestamp}{source_audio.suffix or '.mp3'}"
        shutil.copy2(source_audio, output_path)

        # The cache copy is redundant once the segment owns the audio, and it is the
        # single largest source of disk growth (~24 MB per video, never reclaimed).
        # Drop it only after verifying the copy landed intact. _download_youtube_assets
        # guards on `.exists()`, so a re-request simply re-downloads.
        try:
            if output_path.stat().st_size == source_audio.stat().st_size:
                freed = source_audio.stat().st_size
                source_audio.unlink()
                log(f"  Released cached source audio ({freed / 1048576:.1f} MB): {source_audio.name}")
            else:
                log(f"  Cache copy size mismatch; keeping {source_audio.name}")
        except Exception as e:
            log(f"  Could not release cached source audio: {e}")

        script = source_context.transcript or source_context.source_material or source_context.title or ""
        word_count = len(script.split()) if script else 0
        backend_used = "youtube_ingest"
        speaker_labels = {"primary_host_name": _host_label(primary.get("id", show.host))}
        voices = {}
        duration = get_duration(output_path)
        duration_str = f"{int(duration // 60)}:{int(duration % 60):02d}" if duration else "?"

        SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
        meta_path = SCRIPTS_DIR / f"talk_{segment_type}_{timestamp}.json"
        meta = {
            "type": segment_type,
            "show_id": show_id,
            "show_name": _show_value(show, "name", show_id),
            "host": primary.get("id", _show_value(show, "host", "")),
            "host_name": primary.get("display_name", _host_label(primary.get("id", _show_value(show, "host", "")))),
            "topic": topic,
            "script": script,
            "word_count": word_count,
            "duration_seconds": duration,
            "voices": voices,
            "voice": "" if backend_used == "youtube_ingest" else voices.get("host", ""),
            "speaker_labels": speaker_labels,
            "source_type": source_context.source_type,
            "source_value": source_context.source_value,
            "source_title": source_context.title,
            "source_subreddit": source_context.subreddit,
            "source_story_mode": bool(source_context.story_mode),
            "source_created_utc": source_context.source_created_utc if source_context else None,
            "source_audio_path": source_context.audio_path,
            "transcript_source": source_context.transcript_source,
            "tts_backend": backend_used,
            "audio_backend": backend_used,
            "backend_origin": "local" if backend_used in {"kokoro", "breeze", "qwen", "phonon"} else "cloud" if backend_used in {"minimax", "minimax_async", "google"} else "source" if backend_used == "youtube_ingest" else backend_used,
            "generated_at": station_iso_now(),
        }
        _write_script_record(meta_path, meta)

        _yt_channel = source_context.channel if source_context else ""
        sidecar = output_path.with_suffix(".json")
        with open(sidecar, "w") as f:
            json.dump({
                "type": segment_type,
                "show_id": show_id,
                "show_name": _show_value(show, "name", show_id),
                "host": _show_value(show, "host", ""),
                "topic": topic,
                "short_title": make_short_title(topic, channel=_yt_channel),
                "word_count": word_count,
                "voices": voices,
                "voice": "" if backend_used == "youtube_ingest" else voices.get("host", ""),
                "voice_details": ", ".join(f"{role}: {value}" for role, value in voices.items() if value) or ("" if backend_used == "youtube_ingest" else voices.get("host", "")),
                "speaker_labels": speaker_labels,
                "source_type": source_context.source_type,
                "source_value": source_context.source_value,
                "source_title": source_context.title,
                "source_channel": _yt_channel,
                "source_subreddit": source_context.subreddit,
                "source_story_mode": bool(source_context.story_mode),
                "source_audio_path": source_context.audio_path,
                "tts_backend": backend_used,
                "audio_backend": backend_used,
                "backend_origin": "local" if backend_used in {"kokoro", "breeze", "qwen", "phonon"} else "cloud" if backend_used in {"minimax", "minimax_async", "google"} else "source" if backend_used == "youtube_ingest" else backend_used,
                "generated_at": station_iso_now(),
            }, f, indent=2)

        log(f"  Ingested audio: {output_path.name} ({duration_str})")
        return output_path
    else:
        speaker_labels, voices = _voice_plan(show, segment_type, backend)
        log(f"  Host: {primary.get('id', show.host)} (voice: {voices.get('host', 'am_michael')})")
        if _uses_secondary_host_dialogue(show, segment_type):
            secondary = _secondary_host_assignment(show, primary)
            if secondary:
                log(f"  Co-host: {secondary.get('id', 'guest')} (voice: {voices.get('guest', 'af_bella')})")
        log(f"  TTS backend: {backend}")

        if (
            source_context
            and source_context.source_type == "reddit"
            and segment_type == "reddit_storytelling"
            and not _uses_secondary_host_dialogue(show, segment_type)
        ):
            candidate = _build_reddit_story_script(source_context)
            if len(candidate.split()) >= int(min_words * 0.8):
                script = candidate
                log("  Using direct Reddit story read-through; skipping LLM generation.")
            else:
                log(
                    f"  Direct story text too short ({len(candidate.split())} words); "
                    "falling back to LLM generation."
                )

        if script is None:
            # Build prompt and generate script
            prompt = build_generation_prompt(
                show=show,
                segment_type=segment_type,
                topic=topic,
                speaker_labels=speaker_labels,
                backend=backend,
                station_name=station_name,
                source_context=source_context,
                word_targets=word_targets,
            )

            # Try generation with up to 2 retries
            for attempt in range(3):
                script = run_generation(prompt, segment_type, word_targets=word_targets)
                if script:
                    break
                if attempt < 2:
                    log(f"  Retrying generation (attempt {attempt + 2}/3)...")
                    time.sleep(3)

            if not script:
                if _uses_secondary_host_dialogue(show, segment_type):
                    script = _fallback_two_host_script(show, segment_type, speaker_labels, station_name)
                    if script:
                        log("  Using deterministic two-host fallback script.")
                    else:
                        log("  Failed to generate script")
                        return None
                else:
                    log("  Failed to generate script")
                    return None

    if segment_type == "news_briefing":
        script = _briefing_intro_line(show.name, segment_type) + script

    word_count = len(script.split())
    est_minutes = word_count / 130
    log(f"  Generated {word_count} words (~{est_minutes:.1f} min)")

    # Prepare output
    show_dir = OUTPUT_DIR / show_id
    show_dir.mkdir(parents=True, exist_ok=True)

    timestamp = station_now().strftime("%Y%m%d_%H%M%S")
    topic_slug = _slugify_topic(topic)

    ext = ".mp3" if backend == "minimax" else ".wav"
    output_path = show_dir / f"{segment_type}_{topic_slug}_{timestamp}{ext}"

    # Preprocess for TTS
    processed = preprocess_for_tts(script, backend=backend)
    processed_word_count = len(processed.split())
    min_acceptable = int(min_words * 0.8)
    if processed_word_count < min_acceptable:
        log(
            "  Processed script too short for TTS: "
            f"{processed_word_count} words (need {min_acceptable}+, target {min_words}-{max_words})"
        )
        return None

    # Render audio
    log("  Rendering audio...")
    is_multi_voice = bool(get_segment_type_definition(segment_type).get("multi_voice", False))
    # For Kokoro, preprocess_for_tts strips speaker labels, so detect from the original script.
    # Always the labelled script: `processed` has had HOST_A:/HOST_B: stripped for non-Kokoro backends.
    _detect_source = script
    if not is_multi_voice and re.search(
        r"^(?:HOST|GUEST|HOST_A|HOST_B|HOSTA|HOSTB|[A-Z][A-Z\s.]+)(?:\s*\([^)]+\))?:",
        _detect_source,
        re.MULTILINE,
    ):
        is_multi_voice = True

    use_minimax_final = backend == "minimax" and long_async_enabled and not is_multi_voice

    # A MiniMax render can end up spoken by Kokoro (validation pass, or fallback when
    # MiniMax fails). `processed` carries MiniMax-native markup by then — notably
    # "<#0.5#>" pauses, which Kokoro reads aloud as "number zero point five number".
    # Re-derive the text for the backend that actually speaks it.
    kokoro_text = preprocess_for_tts(script, backend="kokoro") if backend == "minimax" else processed

    if use_minimax_final:
        validate_voice = primary.get("voice_kokoro", show.voices.get("host", "am_michael"))
        validate_path = output_path.with_suffix(".wav")
        log(f"  Kokoro validation pass first using voice '{validate_voice}'...")
        validation_ok = render_single_voice(
            kokoro_text,
            validate_path,
            validate_voice,
            backend="kokoro",
            speed=float(voices.get("host_speed", 1.0)),
            wpm=int(voices.get("host_wpm", 130)),
        )
        if not validation_ok or not validate_path.exists():
            log("  Kokoro validation failed")
            return None

        log("  Kokoro validation passed; requesting MiniMax async final render...")
        async_ok = False
        async_voice = voices.get("host", "Deep_Voice_Man")
        try:
            from station.minimax_tts import generate_speech_async
            async_ok = generate_speech_async(
                processed,
                output_path,
                voice_id=async_voice,
                timeout=max(120.0, float(os.environ.get("MINIMAX_TTS_ASYNC_TIMEOUT", "900"))),
            )
        except Exception as exc:
            log(f"  MiniMax async import/render error: {exc}")

        if async_ok and output_path.exists():
            validate_path.unlink(missing_ok=True)
            backend_used = "minimax_async"
            success = True
        else:
            log("  MiniMax async final render failed; keeping Kokoro-validated output.")
            output_path = validate_path
            backend_used = "kokoro_validated"
            success = True
    elif is_multi_voice:
        # Always pass the original script — render_multi_voice uses _parse_dialogue_parts
        # to split by speaker label, then calls preprocess_for_tts on each chunk
        # individually after voice assignment. All backends need labels present here.
        success = render_multi_voice(_canonical_dialogue_script(script, speaker_labels), output_path, voices, backend=backend)
    elif backend == "minimax":
        host_voice = voices.get("host", "Deep_Voice_Man")
        success = render_single_voice(
            processed,
            output_path,
            host_voice,
            backend="minimax",
            speed=float(voices.get("host_speed", 1.0)),
            wpm=int(voices.get("host_wpm", 130)),
        )
        if not success:
            fallback_voice = primary.get("voice_kokoro", show.voices.get("host", "am_michael"))
            fallback_path = output_path.with_suffix(".wav")
            log(f"  MiniMax render failed; falling back to Kokoro voice '{fallback_voice}'")
            success = render_single_voice(
                kokoro_text,
                fallback_path,
                fallback_voice,
                backend="kokoro",
                speed=float(voices.get("host_speed", 1.0)),
                wpm=int(voices.get("host_wpm", 130)),
            )
            if success:
                output_path = fallback_path
                backend_used = "kokoro_fallback"
    else:
        host_voice = voices.get("host", "am_michael")
        success = render_single_voice(
            processed,
            output_path,
            host_voice,
            backend=backend,
            speed=float(voices.get("host_speed", 1.0)),
            wpm=int(voices.get("host_wpm", 130)),
        )

    fallback_backend = tts_fallback_backend()
    if not success and backend in MAC_TTS_BACKENDS and fallback_backend and fallback_backend != backend:
        # crouch-tts is stopped during H3 video renders on mac01, and can fail like any service.
        _fb_labels, fb_voices = _voice_plan(show, segment_type, fallback_backend)
        fb_path = output_path.with_suffix(".mp3" if fallback_backend == "minimax" else ".wav")
        log(f"  {backend} render failed; falling back to {fallback_backend} voice '{fb_voices.get('host')}'")
        if is_multi_voice:
            success = render_multi_voice(_canonical_dialogue_script(script, _fb_labels), fb_path, fb_voices, backend=fallback_backend)
        else:
            success = render_single_voice(
                preprocess_for_tts(script, backend=fallback_backend),
                fb_path,
                fb_voices.get("host", default_voice_for_backend(fallback_backend, "host")),
                backend=fallback_backend,
                speed=float(fb_voices.get("host_speed", 1.0)),
                wpm=int(fb_voices.get("host_wpm", 130)),
            )
        if success:
            output_path = fb_path
            backend_used = f"{fallback_backend}_fallback"

    if not success or not output_path.exists():
        log("  TTS rendering failed")
        return None

    # Get duration and save metadata
    duration = get_duration(output_path)
    duration_str = f"{int(duration // 60)}:{int(duration % 60):02d}" if duration else "?"

    SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = SCRIPTS_DIR / f"talk_{segment_type}_{timestamp}.json"
    meta = {
        "type": segment_type,
        "show_id": show_id,
        "show_name": show.name,
        "host": primary.get("id", show.host),
        "host_name": primary.get("display_name", _host_label(primary.get("id", show.host))),
        "topic": topic,
        "script": script,
        "word_count": word_count,
        "duration_seconds": duration,
        "voices": voices,
        "voice": "" if backend_used == "youtube_ingest" else voices.get("host", ""),
        "speaker_labels": speaker_labels,
        "source_type": source_context.source_type if source_context else "",
        "source_value": source_context.source_value if source_context else "",
        "source_title": source_context.title if source_context else "",
        "source_subreddit": source_context.subreddit if source_context else "",
        "source_story_mode": bool(source_context.story_mode) if source_context else False,
        "source_created_utc": source_context.source_created_utc if source_context else None,
        "tts_backend": backend_used,
        "audio_backend": backend_used,
        "backend_origin": "local" if backend_used in {"kokoro", "breeze", "qwen", "phonon"} else "cloud" if backend_used in {"minimax", "minimax_async", "google"} else "source" if backend_used == "youtube_ingest" else backend_used,
        "generated_at": station_iso_now(),
    }
    _write_script_record(meta_path, meta)

    # Write a lightweight sidecar next to the audio file for the admin library
    _sc_channel = source_context.channel if source_context else ""
    sidecar = output_path.with_suffix(".json")
    with open(sidecar, "w") as f:
        json.dump({
            "type": segment_type,
            "show_id": show_id,
            "show_name": _show_value(show, "name", show_id),
            "host": primary.get("id", _show_value(show, "host", "")),
            "topic": topic,
            "short_title": make_short_title(topic, channel=_sc_channel),
            "word_count": word_count,
            "voices": voices,
            "voice": "" if backend_used == "youtube_ingest" else voices.get("host", ""),
            "voice_details": ", ".join(f"{role}: {value}" for role, value in voices.items() if value) or ("" if backend_used == "youtube_ingest" else voices.get("host", "")),
            "speaker_labels": speaker_labels,
            "source_type": source_context.source_type if source_context else "",
            "source_value": source_context.source_value if source_context else "",
            "source_title": source_context.title if source_context else "",
            "source_channel": _sc_channel,
            "source_subreddit": source_context.subreddit if source_context else "",
            "source_story_mode": bool(source_context.story_mode) if source_context else False,
            "source_audio_path": source_context.audio_path if source_context else "",
            "tts_backend": backend_used,
            "audio_backend": backend_used,
            "backend_origin": "local" if backend_used in {"kokoro", "breeze", "qwen", "phonon"} else "cloud" if backend_used in {"minimax", "minimax_async", "google"} else "source" if backend_used == "youtube_ingest" else backend_used,
            "generated_at": station_iso_now(),
        }, f, indent=2)

    log(f"  Created: {output_path.name} ({duration_str})")
    return output_path


def generate_for_show(
    show_id: str,
    schedule: StationSchedule,
    count: int = 3,
    segment_type: str | None = None,
    topic: str | None = None,
    source_type: str = "",
    source_value: str = "",
    source_lookback_days: int = 7,
    source_selection_strategy: str = "latest",
    include_topic: bool = True,
) -> int:
    """Generate segments for a specific show."""
    if show_id not in schedule.shows:
        log(f"Unknown show: {show_id}")
        log(f"Available: {', '.join(schedule.shows.keys())}")
        return 0

    show = schedule.shows[show_id]
    station_name = schedule.station_name
    base_source_type = source_type
    base_source_value = source_value
    if base_source_type and not base_source_value:
        base_source_type = ""
    base_source_lookback_days = source_lookback_days
    base_source_selection_strategy = source_selection_strategy
    requested_segment_type = segment_type or "random"
    explicit_source_required = requested_segment_type in SOURCE_REQUIRED_SEGMENT_TYPES
    if explicit_source_required and not (base_source_type and base_source_value) and not getattr(show, "source_rules", []):
        log(f"  Segment type '{requested_segment_type}' requires a configured source rule or an explicit source.")
        return 0
    used_source_keys = _used_source_keys_for_show(show_id)
    if not include_topic:
        topic = ""

    log(f"\n{'='*60}")
    log(f"Generating {count} segments for: {show.name}")
    log(f"{'='*60}")

    success = 0
    # A slot whose chosen source fails the size gate tries again with the next
    # source instead of being spent: a subreddit with a few thin posts at the top
    # otherwise loses a segment per thin post, every run.
    max_rejected_retries = 3
    rejected_retries = 0
    i = 0
    while i < count:
        iter_source_type = base_source_type
        iter_source_value = base_source_value
        iter_source_lookback_days = base_source_lookback_days
        iter_source_selection_strategy = base_source_selection_strategy
        selected_source_rule = None
        selected_source_context: SourceContext | None = None
        _agnostic_types = {"station_id", "show_intro", "show_outro", "news_briefing"}
        _show_seg_types = list(getattr(show, "segment_types", []) or [])
        _all_agnostic = bool(_show_seg_types) and all(s in _agnostic_types for s in _show_seg_types)
        auto_source = (
            not iter_source_type
            and not iter_source_value
            and requested_segment_type in {"random", "reddit_post", "reddit_storytelling", "jokes", "youtube"}
            and not _all_agnostic
        )
        if auto_source:
            for candidate_rule in _ordered_source_rules_for_show(show, show_id, requested_segment_type):
                # "random" resolves to a concrete type only after the source is
                # known; mirror that here so the size filter still applies.
                _filter_seg = requested_segment_type
                if _filter_seg == "random" and str(candidate_rule["type"]).lower() in {
                    "reddit", "reddit_subreddit", "reddit_thread"
                }:
                    # Judge the source by the segment the rule will actually make: a
                    # jokes rule judged as reddit_post needs 220+ words and never passes.
                    _filter_seg = str(candidate_rule.get("segment_type") or "reddit_post")
                _rule_def = get_segment_type_definition(_filter_seg) if _filter_seg != "random" else {}
                _rule_n_min = int(_rule_def.get("items_per_segment_min", 0) or 0)
                if _rule_n_min > 1 and str(candidate_rule["type"]).lower() == "reddit_subreddit":
                    # Bundle types need several posts, so test for the bundle here: a
                    # subreddit too thin for one falls through to the next rule instead
                    # of failing the segment after it has been chosen.
                    ctx = _fetch_reddit_bundle(
                        candidate_rule["value"],
                        lookback_days=int(candidate_rule["lookback_days"]),
                        selection_strategy=str(candidate_rule["selection_strategy"]),
                        used_source_keys=used_source_keys,
                        n_min=_rule_n_min,
                        n_max=max(_rule_n_min, int(_rule_def.get("items_per_segment_max", _rule_n_min) or _rule_n_min)),
                    )
                else:
                    ctx = load_source_context(
                        candidate_rule["type"],
                        candidate_rule["value"],
                        lookback_days=int(candidate_rule["lookback_days"]),
                        selection_strategy=str(candidate_rule["selection_strategy"]),
                        used_source_keys=used_source_keys,
                        segment_type=_filter_seg,
                    )
                if ctx:
                    selected_source_rule = candidate_rule
                    selected_source_context = ctx
                    iter_source_type = str(candidate_rule["type"])
                    iter_source_value = str(candidate_rule["value"])
                    iter_source_lookback_days = int(candidate_rule["lookback_days"])
                    iter_source_selection_strategy = str(candidate_rule["selection_strategy"])
                    break
            if not selected_source_context and explicit_source_required:
                log(f"  No unused source items available for source-driven segment type '{requested_segment_type}'.")
                break

        # Pick segment type
        if segment_type:
            st = segment_type
        elif selected_source_rule and selected_source_rule.get("segment_type"):
            st = str(selected_source_rule["segment_type"])
        elif iter_source_type in {"reddit", "reddit_subreddit", "reddit_thread"}:
            st = "reddit_post"
        elif iter_source_type in {"youtube", "youtube_channel", "youtube_playlist", "youtube_video"}:
            st = "youtube"
        elif iter_source_type == "rss_article":
            st = "article"
        else:
            eligible_segment_types = list(show.segment_types)
            if not selected_source_context and not iter_source_type and not iter_source_value:
                non_source_segment_types = [s for s in eligible_segment_types if s not in SOURCE_REQUIRED_SEGMENT_TYPES]
                if non_source_segment_types:
                    # If auto_source was attempted but found nothing and all fallback types
                    # are structural segments, skip — generating intro/outro/station_id as
                    # a substitute for unavailable source content causes infinite scheduler loops.
                    if auto_source and all(s in _agnostic_types for s in non_source_segment_types):
                        log(f"  [{i+1}/{count}] No source content available; skipping structural fallback to prevent overflow.")
                        i += 1
                        continue
                    eligible_segment_types = non_source_segment_types
            st = random.choice(eligible_segment_types)

        log(f"\n[{i+1}/{count}]")

        selected_key = (
            _canonical_source_key(selected_source_context.source_type, selected_source_context.source_value)
            if selected_source_context else ""
        )
        key_was_used = bool(selected_key) and selected_key in used_source_keys
        result = generate_segment(
            show,
            st,
            topic=topic,
            source_type=iter_source_type,
            source_value=iter_source_value,
            source_lookback_days=iter_source_lookback_days,
            source_selection_strategy=iter_source_selection_strategy,
            source_context=selected_source_context,
            used_source_keys=used_source_keys,
            station_name=station_name,
            include_topic=include_topic,
        )
        rejected = (
            not result and selected_key and not key_was_used and selected_key in used_source_keys
        )
        if rejected and rejected_retries < max_rejected_retries:
            rejected_retries += 1
            log(f"  [{i+1}/{count}] Trying the next source for this slot.")
            continue
        rejected_retries = 0
        if result:
            success += 1
            if selected_source_context:
                used_key = _canonical_source_key(
                    selected_source_context.source_type,
                    selected_source_context.source_value,
                )
                if used_key:
                    used_source_keys.add(used_key)
            _record_source_rotation(show_id, selected_source_rule)

        if i < count - 1:
            time.sleep(2)
        i += 1

    return success


def generate_for_current(schedule: StationSchedule, count: int = 3) -> int:
    """Generate segments for the currently active show."""
    resolved = schedule.resolve()
    return generate_for_show(resolved.show_id, schedule, count)


def generate_all(schedule: StationSchedule, count_per_show: int = 3) -> dict[str, int]:
    """Generate content for all shows."""
    log("=== WRIT-FM Full Talk Content Generation ===")
    log(f"Generating {count_per_show} segments per show")

    results = {}
    for show_id in schedule.shows:
        results[show_id] = generate_for_show(show_id, schedule, count_per_show)
        time.sleep(3)

    log("\n=== Generation Complete ===")
    total = 0
    for show_id, count in results.items():
        show = schedule.shows[show_id]
        log(f"  {show.name}: {count}/{count_per_show}")
        total += count

    log(f"Total: {total} segments generated")
    return results


def count_segments() -> dict[str, int]:
    """Count existing segments per show."""
    counts = {}
    if OUTPUT_DIR.exists():
        for show_dir in OUTPUT_DIR.iterdir():
            if show_dir.is_dir():
                wavs = list(show_dir.glob("*.wav"))
                counts[show_dir.name] = len(wavs)
    return counts


# =============================================================================
# CLI
# =============================================================================


def main():
    parser = argparse.ArgumentParser(description="WRIT-FM Talk Segment Generator")
    parser.add_argument("--show", help="Show ID to generate for (default: current show)")
    parser.add_argument("--type", dest="segment_type", help="Specific segment type")
    parser.add_argument("--topic", help="Specific topic")
    parser.add_argument("--no-topic", action="store_true", help="Disable automatic topic selection")
    parser.add_argument("--source-type", help="Optional source type (url, reddit, youtube)")
    parser.add_argument("--source-value", help="Optional source value (URL, Reddit thread/subreddit, or YouTube link)")
    parser.add_argument("--count", type=int, default=3, help="Segments to generate (default: 3)")
    parser.add_argument("--all", action="store_true", help="Generate for all shows")
    parser.add_argument("--status", action="store_true", help="Show segment counts per show")
    parser.add_argument("--list-types", action="store_true", help="List segment types")
    parser.add_argument("--list-topics", help="List topics for a focus area")

    args = parser.parse_args()

    if args.list_types:
        print("\n=== Segment Types ===\n")
        short = []
        long = []
        for st, cfg in SEGMENT_DEFINITIONS.items():
            mn, mx = segment_word_targets(st)
            bucket = short if mx < 500 else long
            bucket.append((st, mn, mx, bool(cfg.get("multi_voice", False))))
        print("Long-form (primary content):")
        for st, mn, mx, multi in sorted(long):
            suffix = " [multi]" if multi else ""
            print(f"  {st:20s} {mn}-{mx} words{suffix}")
        print("\nShort-form (transitions):")
        for st, mn, mx, multi in sorted(short):
            suffix = " [multi]" if multi else ""
            print(f"  {st:20s} {mn}-{mx} words{suffix}")
        return 0

    if args.list_topics:
        focus = args.list_topics
        pool = TOPIC_POOLS.get(focus)
        if not pool:
            print(f"Unknown focus: {focus}")
            print(f"Available: {', '.join(TOPIC_POOLS.keys())}")
            return 1
        print(f"\n=== Topics: {focus} ===\n")
        for i, topic in enumerate(pool, 1):
            print(f"  {i:2d}. {topic}")
        return 0

    # Load schedule
    try:
        schedule = load_schedule(SCHEDULE_PATH)
        log(f"Loaded schedule with {len(schedule.shows)} shows")
    except Exception as e:
        log(f"Failed to load schedule: {e}")
        return 1

    if args.status:
        counts = count_segments()
        print("\n=== Talk Segment Inventory ===\n")
        for show_id, show in schedule.shows.items():
            c = counts.get(show_id, 0)
            status = "OK" if c >= 6 else "LOW" if c >= 3 else "EMPTY"
            print(f"  {show.name:30s} {c:3d} segments  [{status}]")
        total = sum(counts.values())
        print(f"\n  Total: {total} segments")
        return 0

    # Generate
    if args.all:
        generate_all(schedule, args.count)
    elif args.show:
        generated = generate_for_show(
            args.show,
            schedule,
            args.count,
            args.segment_type,
            args.topic,
            args.source_type or "",
            args.source_value or "",
            include_topic=not args.no_topic,
        )
        if generated == 0:
            log(f"ERROR: 0/{args.count} segments generated successfully")
            return 1
        if generated < args.count:
            log(f"WARNING: Only {generated}/{args.count} segments generated successfully")
    else:
        if args.segment_type or args.topic:
            resolved = schedule.resolve()
            generate_for_show(
                resolved.show_id,
                schedule,
                args.count,
                args.segment_type,
                args.topic,
                args.source_type or "",
                args.source_value or "",
                include_topic=not args.no_topic,
            )
        else:
            generate_for_current(schedule, args.count)

    return 0


if __name__ == "__main__":
    sys.exit(main())
