import unittest
from datetime import datetime, timedelta, timezone

from nightadmin.cleanup import Quarantine  # noqa: F401  (ensures package import order)
from nightadmin.llm import LLMError
from nightadmin.news import (
    NewsItem,
    canonical_url,
    clean_text,
    parse_feed,
    select_items,
    summarize,
)

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
  <title>Example</title>
  <item>
    <title>New chip announced &amp; shipped</title>
    <link>https://example.com/chip?utm_source=rss</link>
    <description><![CDATA[<p>A <strong>fast</strong> chip.</p>]]></description>
    <pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Second story</title>
    <link>https://example.com/second</link>
  </item>
</channel></rss>
"""

ATOM = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Example</title>
  <entry>
    <title>Local model release</title>
    <link rel="alternate" href="https://example.org/release"/>
    <summary type="html">&lt;p&gt;A new &lt;em&gt;small&lt;/em&gt; model.&lt;/p&gt;</summary>
    <updated>2026-12-01T09:30:00Z</updated>
  </entry>
</feed>
"""


class FakeClient:
    def __init__(self, answer: str | Exception):
        self.answer = answer
        self.calls = 0

    def chat(self, system: str, user: str, options=None) -> str:
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class ParseTests(unittest.TestCase):
    def test_rss(self) -> None:
        items = parse_feed(RSS, "Example")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].title, "New chip announced & shipped")
        self.assertEqual(items[0].link, "https://example.com/chip")
        self.assertIn("fast chip", items[0].summary)
        self.assertIsNotNone(items[0].published)

    def test_atom(self) -> None:
        items = parse_feed(ATOM, "Atom")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].link, "https://example.org/release")
        self.assertEqual(items[0].summary, "A new small model.")
        self.assertEqual(items[0].published.year, 2026)

    def test_clean_text_strips_markup_and_entities(self) -> None:
        self.assertEqual(clean_text("<p>Hello &amp; <b>bye</b></p>"), "Hello & bye")

    def test_canonical_url_removes_tracking(self) -> None:
        self.assertEqual(
            canonical_url("https://Example.com/a?utm_source=x&id=2#frag"),
            "https://example.com/a?id=2",
        )


class SelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        now = datetime.now(timezone.utc)
        self.now = now
        self.items = [
            NewsItem("A", "Fresh one", "https://a/1", published=now - timedelta(hours=1)),
            NewsItem("A", "Fresh two", "https://a/2", published=now - timedelta(hours=2)),
            NewsItem("B", "Fresh three", "https://b/1", published=now - timedelta(hours=3)),
            NewsItem("B", "Old story", "https://b/2", published=now - timedelta(days=5)),
            NewsItem("B", "Seen story", "https://b/3", published=now - timedelta(hours=4)),
        ]

    def test_filters_seen_and_stale(self) -> None:
        selected, skipped, fetched = select_items(
            self.items,
            seen_urls={"https://b/3"},
            max_total=10,
            max_age_hours=48,
            now=self.now,
        )
        self.assertEqual(fetched, 5)
        self.assertEqual(skipped, 1)
        self.assertEqual(len(selected), 3)
        self.assertNotIn("Old story", [item.title for item in selected])

    def test_balances_sources(self) -> None:
        selected, _, _ = select_items(
            self.items, seen_urls=set(), max_total=2, max_age_hours=48, now=self.now
        )
        self.assertEqual([item.source for item in selected], ["A", "B"])

    def test_duplicate_titles_are_skipped(self) -> None:
        now = self.now
        items = [
            NewsItem("A", "Same story!", "https://a/1", published=now),
            NewsItem("B", "Same story", "https://b/1", published=now),
        ]
        selected, skipped, _ = select_items(
            items, seen_urls=set(), max_total=10, max_age_hours=48, now=now
        )
        self.assertEqual(len(selected), 1)
        self.assertEqual(skipped, 1)


class SummarizeTests(unittest.TestCase):
    def setUp(self) -> None:
        now = datetime.now(timezone.utc)
        self.items = [
            NewsItem("A", "Chip news", "https://a/1", "details", published=now),
            NewsItem("B", "Model news", "https://b/1", "details", published=now),
        ]

    def test_valid_model_json(self) -> None:
        answer = (
            '{"top": [{"title": "Chip surge", "why": "Faster laptops.", "ids": [0]},'
            ' {"title": "Small model", "why": "Runs on CPU.", "ids": [1, 0]}],'
            ' "notable": ["Something else"]}'
        )
        digest = summarize(self.items, FakeClient(answer))
        self.assertTrue(digest.llm_used)
        self.assertEqual(len(digest.stories), 2)
        self.assertEqual(digest.stories[0].sources, [("A", "https://a/1")])
        self.assertEqual(digest.stories[1].sources, [("B", "https://b/1"), ("A", "https://a/1")])
        self.assertEqual(digest.notable, ["Something else"])

    def test_hallucinated_ids_fall_back(self) -> None:
        answer = '{"top": [{"title": "Made up", "why": "x", "ids": [99]}], "notable": []}'
        digest = summarize(self.items, FakeClient(answer))
        self.assertFalse(digest.llm_used)
        self.assertIn("no valid top stories", digest.llm_error or "")
        self.assertEqual(len(digest.stories), 2)
        self.assertEqual(digest.stories[0].sources[0][1], "https://a/1")

    def test_llm_error_falls_back(self) -> None:
        digest = summarize(self.items, FakeClient(LLMError("offline")))
        self.assertFalse(digest.llm_used)
        self.assertIn("offline", digest.llm_error or "")
        self.assertEqual(len(digest.stories), 2)

    def test_deadline_skips_model(self) -> None:
        client = FakeClient("{}")
        digest = summarize(self.items, client, deadline=0.0)
        self.assertEqual(client.calls, 0)
        self.assertIn("deadline", digest.llm_error or "")


if __name__ == "__main__":
    unittest.main()
