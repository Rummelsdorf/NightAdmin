"""RSS/Atom news fetching, de-duplication, and local-LLM summarization."""

from __future__ import annotations

import hashlib
import html
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .llm import ChatOptions, LLMError, Ollama, parse_json_response

USER_AGENT = "NightAdmin/0.1 (+local nightly report)"
TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "ref", "source")
TAG_RE = re.compile(r"<[^>]+>")
SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
SPACE_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class NewsItem:
    source: str
    title: str
    link: str
    summary: str = ""
    published: datetime | None = None

    @property
    def fingerprint(self) -> str:
        normalized = re.sub(r"[^a-z0-9 ]", "", self.title.lower())
        normalized = SPACE_RE.sub(" ", normalized).strip()
        return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


@dataclass
class FeedStatus:
    name: str
    url: str
    items: int = 0
    error: str | None = None


@dataclass
class Story:
    title: str
    why: str
    sources: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class NewsDigest:
    stories: list[Story] = field(default_factory=list)
    notable: list[str] = field(default_factory=list)
    feeds: list[FeedStatus] = field(default_factory=list)
    fetched: int = 0
    fresh: int = 0
    skipped_seen: int = 0
    items: list[NewsItem] = field(default_factory=list)
    llm_used: bool = False
    llm_error: str | None = None

    @property
    def source_count(self) -> int:
        return len({story.sources[0][0] for story in self.stories if story.sources})


# ---------------------------------------------------------------------------
# Fetching and parsing
# ---------------------------------------------------------------------------


def canonical_url(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith(TRACKING_PREFIXES)
    ]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, urlencode(query), ""))


def clean_text(raw: str, limit: int = 400) -> str:
    text = SCRIPT_RE.sub(" ", raw or "")
    text = TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = SPACE_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(element: ET.Element, names: Iterable[str]) -> str:
    for child in element:
        if _localname(child.tag) in names and (child.text or "").strip():
            return (child.text or "").strip()
    return ""


def _atom_link(element: ET.Element) -> str:
    fallback = ""
    for child in element:
        if _localname(child.tag) != "link":
            continue
        href = child.attrib.get("href", "").strip()
        if not href:
            continue
        if child.attrib.get("rel", "alternate") == "alternate":
            return href
        fallback = fallback or href
    return fallback


def _parse_date(value: str) -> datetime | None:
    value = value.strip()
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def parse_feed(data: bytes, source: str, limit: int = 10) -> list[NewsItem]:
    """Parse RSS 2.0, RSS 1.0/RDF, or Atom into NewsItems."""
    root = ET.fromstring(data)
    items: list[NewsItem] = []
    if _localname(root.tag) == "feed":
        entries = [el for el in root if _localname(el.tag) == "entry"]
        for entry in entries:
            title = clean_text(_child_text(entry, {"title"}), 300)
            link = _atom_link(entry)
            if not title or not link:
                continue
            summary = _child_text(entry, {"summary", "content"})
            published = _parse_date(_child_text(entry, {"published", "updated", "date"}))
            items.append(NewsItem(source, title, canonical_url(link), clean_text(summary), published))
    else:
        entries = [el for el in root.iter() if _localname(el.tag) == "item"]
        for entry in entries:
            title = clean_text(_child_text(entry, {"title"}), 300)
            link = _child_text(entry, {"link"})
            if not link:
                guid = _child_text(entry, {"guid"})
                if guid.startswith("http"):
                    link = guid
            if not title or not link:
                continue
            summary = _child_text(entry, {"description", "summary", "encoded"})
            published = _parse_date(_child_text(entry, {"pubdate", "date", "published", "updated"}))
            items.append(NewsItem(source, title, canonical_url(link), clean_text(summary), published))
    return items[:limit]


def fetch_feed(name: str, url: str, *, timeout: float, limit: int) -> tuple[FeedStatus, list[NewsItem]]:
    status = FeedStatus(name=name, url=url)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5",
            "Accept-Encoding": "identity",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(2_000_000)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        status.error = str(getattr(exc, "reason", exc))[:200]
        return status, []
    try:
        items = parse_feed(data, name, limit=limit)
    except ET.ParseError as exc:
        status.error = f"invalid XML: {exc}"
        return status, []
    status.items = len(items)
    return status, items


def fetch_all(feeds: list[dict[str, Any]], *, timeout: float, limit: int) -> tuple[list[FeedStatus], list[NewsItem]]:
    statuses: list[FeedStatus] = []
    items: list[NewsItem] = []
    if not feeds:
        return statuses, items
    with ThreadPoolExecutor(max_workers=min(8, len(feeds))) as pool:
        futures = {
            pool.submit(
                fetch_feed,
                str(feed.get("name", feed["url"])),
                str(feed["url"]),
                timeout=timeout,
                limit=limit,
            ): feed
            for feed in feeds
        }
        for future in as_completed(futures):
            feed = futures[future]
            try:
                status, feed_items = future.result()
            except Exception as exc:  # noqa: BLE001 - one feed must not kill the run
                status = FeedStatus(
                    name=str(feed.get("name", feed["url"])), url=str(feed["url"]), error=str(exc)[:200]
                )
                feed_items = []
            statuses.append(status)
            items.extend(feed_items)
    statuses.sort(key=lambda status: status.name.lower())
    return statuses, items


def select_items(
    items: list[NewsItem],
    *,
    seen_urls: set[str],
    max_total: int,
    max_age_hours: int,
    now: datetime | None = None,
) -> tuple[list[NewsItem], int, int]:
    """Filter repeats and stale items, newest first. Returns (fresh, skipped_seen, fetched)."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)
    seen_fingerprints: set[str] = set()
    fresh: list[NewsItem] = []
    skipped = 0
    for item in items:
        if item.link in seen_urls or item.fingerprint in seen_fingerprints:
            skipped += 1
            continue
        if item.published and item.published < cutoff:
            continue
        seen_fingerprints.add(item.fingerprint)
        fresh.append(item)

    def sort_key(item: NewsItem) -> float:
        return item.published.timestamp() if item.published else 0.0

    fresh.sort(key=sort_key, reverse=True)

    # Round-robin across sources so one prolific feed cannot flood the report.
    by_source: dict[str, list[NewsItem]] = {}
    for item in fresh:
        by_source.setdefault(item.source, []).append(item)
    balanced: list[NewsItem] = []
    while len(balanced) < max_total and any(by_source.values()):
        for source in list(by_source):
            bucket = by_source[source]
            if not bucket:
                by_source.pop(source)
                continue
            balanced.append(bucket.pop(0))
            if len(balanced) >= max_total:
                break
    return balanced, skipped, len(items)


# ---------------------------------------------------------------------------
# Summarization
# ---------------------------------------------------------------------------

EDITOR_SYSTEM = """You are NightAdmin's news editor. You write a short, factual tech
briefing for one person, based ONLY on the items you are given. Never invent
facts, links, numbers, or product names. If items conflict, say so briefly.
Prefer concrete developments over hype. Today is {date}."""

FINAL_SYSTEM = EDITOR_SYSTEM + """
Produce JSON only, shaped exactly as:
{"top": [{"title": "short headline", "why": "one sentence on why it matters",
          "ids": [3, 7]}],
 "notable": ["one short line", "..."]}

Rules: 3-6 top stories, at most 5 notable lines. Use only ids from the supplied
item list; never output a URL or an id that is not in the list. Order top
stories by importance for a software engineer interested in AI. Do not repeat
the same story twice."""


def _render_prompt(template: str, date: str) -> str:
    # The templates contain literal JSON braces, so str.format() is unsafe.
    return template.replace("{date}", date)


def _item_lines(items: list[NewsItem], start_id: int = 0) -> tuple[str, dict[int, NewsItem]]:
    lines = []
    mapping: dict[int, NewsItem] = {}
    for index, item in enumerate(items, start=start_id):
        summary = f" — {item.summary[:200]}" if item.summary else ""
        lines.append(f"{index} | {item.source} | {item.title}{summary}")
        mapping[index] = item
    return "\n".join(lines), mapping


def summarize(
    items: list[NewsItem],
    client: Ollama,
    *,
    max_top: int = 6,
    deadline: float | None = None,
) -> NewsDigest:
    """One local-LLM pass, with a deterministic no-LLM fallback.

    A single pass keeps a 2B CPU model inside the nightly time budget. The
    model cites item ids instead of URLs, so links in the report always come
    from the feed and cannot be hallucinated.
    """
    digest = NewsDigest(items=items, fetched=len(items), fresh=len(items))
    if not items:
        return digest
    if deadline is not None and _now() > deadline:
        digest.llm_error = "deadline reached before news summarization"
        return _fallback(items, digest)

    date = datetime.now().strftime("%Y-%m-%d")
    body, mapping = _item_lines(items)
    user = (
        f"News items, one per line (id | source | title — summary):\n\n{body}\n\n"
        "Return the JSON briefing now."
    )
    num_predict = min(800, 120 + 40 * len(items))
    try:
        payload = parse_json_response(
            client.chat(
                _render_prompt(FINAL_SYSTEM, date),
                user,
                ChatOptions(temperature=0.2, num_predict=num_predict, num_ctx=4096, json_mode=True),
            )
        )
        stories = _validate_stories(payload, mapping, max_top)
        notable = _validate_notable(payload)
        if not stories:
            raise LLMError("model returned no valid top stories")
        digest.stories = stories
        digest.notable = notable
        digest.llm_used = True
        return digest
    except (LLMError, ValueError, TypeError) as exc:
        digest.llm_error = f"news summarization failed: {exc}"
        return _fallback(items, digest)


def _validate_stories(payload: Any, mapping: dict[int, NewsItem], max_top: int) -> list[Story]:
    if not isinstance(payload, dict):
        return []
    raw = payload.get("top")
    if not isinstance(raw, list):
        return []
    stories: list[Story] = []
    used_titles: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title", "")).strip()
        why = str(entry.get("why", "")).strip()
        if not title:
            continue
        key = re.sub(r"\W+", "", title.lower())
        if key in used_titles:
            continue
        ids = entry.get("ids", [])
        if not isinstance(ids, list):
            ids = []
        sources: list[tuple[str, str]] = []
        for raw_id in ids:
            try:
                item = mapping.get(int(raw_id))
            except (TypeError, ValueError):
                item = None
            if item and (item.source, item.link) not in sources:
                sources.append((item.source, item.link))
        if not sources:
            continue
        used_titles.add(key)
        stories.append(Story(title=title[:160], why=why[:260], sources=sources[:3]))
        if len(stories) >= max_top:
            break
    return stories


def _validate_notable(payload: Any) -> list[str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("notable"), list):
        return []
    lines = []
    for entry in payload["notable"]:
        text = str(entry).strip().lstrip("-*• ").strip()
        if text:
            lines.append(text[:200])
    return lines[:5]


def _fallback(items: list[NewsItem], digest: NewsDigest) -> NewsDigest:
    """No-LLM digest: newest items with their source, nothing invented."""
    stories = []
    for item in items[:6]:
        why = item.summary[:180] if item.summary else "Headline from the feed."
        stories.append(Story(item.title, why, [(item.source, item.link)]))
    digest.stories = stories
    digest.notable = [f"{item.title} ({item.source})" for item in items[6:12]]
    digest.llm_used = False
    return digest


def _now() -> float:
    return time.monotonic()


# ---------------------------------------------------------------------------
# Orchestration helper
# ---------------------------------------------------------------------------


def collect(
    cfg: dict[str, Any],
    client: Ollama,
    *,
    seen_urls: set[str] | None = None,
    deadline: float | None = None,
) -> NewsDigest:
    news_cfg = cfg["news"]
    statuses, items = fetch_all(
        list(news_cfg["feeds"]),
        timeout=float(news_cfg.get("timeout_seconds", 20)),
        limit=int(news_cfg.get("max_items_per_feed", 10)),
    )
    selected, skipped_seen, fetched = select_items(
        items,
        seen_urls=seen_urls or set(),
        max_total=int(news_cfg.get("max_total_items", 40)),
        max_age_hours=int(news_cfg.get("max_age_hours", 48)),
    )
    digest = summarize(
        selected,
        client,
        max_top=6,
        deadline=deadline,
    )
    digest.feeds = statuses
    digest.fetched = fetched
    digest.fresh = len(selected)
    digest.skipped_seen = skipped_seen
    digest.items = selected
    return digest
