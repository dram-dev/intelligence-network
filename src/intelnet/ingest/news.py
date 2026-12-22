"""Reading-list RSS (agencies, Extension, the farm press, Google News proxies) → items."""
from __future__ import annotations

import logging
import re
import time
from functools import lru_cache

import feedparser
import requests
import yaml
from digest_core.ingest.rss import fetch_feeds

from intelnet.config import CONFIG_DIR, settings
from intelnet.ingest.base import IngestedItem, IngestorBase

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _config() -> dict:
    path = CONFIG_DIR / "news_feeds.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def feed_list() -> list[dict]:
    return list(_config().get("feeds") or [])


def blocked() -> list[str]:
    """Title patterns that are never news, whichever feed carries them (`block`)."""
    return [str(x) for x in _config().get("block") or []]


def title_key(title: str) -> str:
    """The story, not the copy: lowercase words, a Google News ' - Publisher' tail dropped, so the
    same story from two queries (or two nights) is one."""
    head, sep, tail = title.rpartition(" - ")
    text = head if sep and len(head) >= 12 and len(tail) <= 60 else title
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def fresh(items: list[IngestedItem], seen: set[str]) -> list[IngestedItem]:
    """Each story once: not seen in the last days (`seen`, updated) nor earlier in this batch."""
    out = []
    for item in items:
        key = title_key(item.title)
        if key and key in seen:
            continue
        seen.add(key)
        out.append(item)
    if len(out) < len(items):
        logger.info("news: %d repeats of stories already in", len(items) - len(out))
    return out


def _hits(item: IngestedItem, pattern: str) -> bool:
    return re.search(pattern, f"{item.title}\n{item.content or ''}", re.I) is not None


def apply_filters(items: list[IngestedItem], feeds: list[dict]) -> list[IngestedItem]:
    """Keep only the items their feed's `include` / `exclude` patterns allow.

    Some feeds are worth reading for a narrow slice of what they publish: a
    state agency newsroom that mostly announces fairs but is the authority on
    pesticide cases (`include`), or an air-quality feed that always carries a
    "currently no alerts" placeholder (`exclude`). A feed with neither pattern
    passes everything through.
    """
    rules = {f.get("name", f.get("url")): (f.get("include"), f.get("exclude")) for f in feeds}
    block = [re.compile(b, re.I) for b in blocked()]
    kept: list[IngestedItem] = []
    for item in items:
        if any(b.search(item.title or "") for b in block):
            continue
        include, exclude = rules.get((item.metadata or {}).get("feed"), (None, None))
        if include and not _hits(item, include):
            continue
        if exclude and _hits(item, exclude):
            continue
        kept.append(item)
    if len(kept) < len(items):
        logger.info("news: filters dropped %d of %d items", len(items) - len(kept), len(items))
    return kept


class NewsIngestor(IngestorBase):
    """State-scoped environmental news for the digest's reading list."""

    name = "news"
    tags = ("news",)
    order = 10

    def fetch(self) -> list[IngestedItem]:
        from intelnet import db

        feeds = feed_list()
        items: list[IngestedItem] = []
        agent, feedparser.USER_AGENT = feedparser.USER_AGENT, settings.nws_user_agent
        try:
            for f in feeds:                               # one at a time: an empty feed is tried again
                got = fetch_feeds([f], self.name, default_limit=15)
                if not got and not is_search(f):
                    time.sleep(RETRY_AFTER)
                    got = fetch_feeds([f], self.name, default_limit=15)
                empty = not got and not is_search(f)
                note_empty(f, empty=not got, why=why_empty(f) if empty and empty_runs(f) + 1 >= EMPTY_RUNS else None)
                items += got
        finally:
            feedparser.USER_AGENT = agent
        items = apply_filters(items, feeds)
        return fresh(items, {title_key(t) for t in db.recent_item_titles(days=3)})


RETRY_AFTER = 5                # seconds before a second try
EMPTY_RUNS = 3                 # empty runs in a row before the nightly check names a site feed


def is_search(f: dict) -> bool:
    """A search (Google News) can rightly come back empty; a site's own feed always lists something."""
    return "news.google.com/rss/search" in str(f.get("url") or "")


def _key(f: dict) -> str:
    return str(f.get("name") or f.get("url"))


def empty_runs(f: dict) -> int:
    from intelnet import db

    try:
        return int(db.kv_get(f"news_empty:{_key(f)}") or 0)
    except Exception:  # noqa: BLE001
        return 0


def why_empty(f: dict) -> str:
    """What the site answered, for the nightly check: 'HTTP 404' (moved), 'HTTP 429' (turned away),
    'HTTP 200, text/html' (a page, not a feed), or the connection error. feedparser keeps none of it."""
    try:
        r = requests.get(str(f["url"]), headers={"User-Agent": settings.nws_user_agent}, timeout=20)
    except Exception as exc:  # noqa: BLE001 — never log the text: some feed URLs carry keys
        return type(exc).__name__
    if r.status_code != 200:
        return f"HTTP {r.status_code}"
    kind = (r.headers.get("content-type") or "?").split(";")[0].strip()
    return f"HTTP 200, {kind}" if "xml" not in kind and "rss" not in kind else "HTTP 200, no items"


def note_empty(f: dict, *, empty: bool, why: str | None = None) -> None:
    """Count a feed's empty runs in a row (kv `news_empty:<name>`), and what the site answered
    (`news_empty_why:<name>`), for the nightly check."""
    from intelnet import db

    try:
        db.kv_set(f"news_empty:{_key(f)}", str(empty_runs(f) + 1 if empty else 0))
        if why or not empty:
            db.kv_set(f"news_empty_why:{_key(f)}", why or "")
    except Exception:  # noqa: BLE001 — bookkeeping never stops the ingest
        pass


def empty_feeds(runs: int = EMPTY_RUNS) -> list[str]:
    """Site feeds that came back empty `runs` times in a row (blocked, moved or down), each with
    what the site last answered: 'Some Blog (HTTP 404)'."""
    from intelnet import db

    out = []
    for f in feed_list():
        if is_search(f) or empty_runs(f) < runs:
            continue
        why = db.kv_get(f"news_empty_why:{_key(f)}")
        out.append(f"{f.get('name')} ({why})" if why else str(f.get("name")))
    return out
