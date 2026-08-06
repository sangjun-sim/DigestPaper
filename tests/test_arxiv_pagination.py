import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import arxiv_digest


def make_entry(index):
    paper_id = f"2608.{index:05d}"
    return {
        "id": f"http://arxiv.org/abs/{paper_id}v1",
        "link": f"https://arxiv.org/abs/{paper_id}v1",
        "title": f"Paper {index}",
        "summary": f"Abstract: Abstract {index}",
        "authors": [{"name": "Researcher"}],
        "published": "2026-08-05T00:00:00Z",
        "updated": "2026-08-05T00:00:00Z",
    }


class ArxivPaginationTests(unittest.TestCase):
    def test_api_url_uses_start_and_page_size(self):
        with patch.object(arxiv_digest, "ARXIV_API_MAX_RESULTS", 100):
            url = arxiv_digest._api_url(
                "cond-mat.mtrl-sci",
                arxiv_digest.datetime(2026, 8, 1, tzinfo=arxiv_digest.timezone.utc),
                arxiv_digest.datetime(2026, 8, 2, tzinfo=arxiv_digest.timezone.utc),
                start=200,
            )
        query = parse_qs(urlparse(url).query)
        self.assertEqual(query["start"], ["200"])
        self.assertEqual(query["max_results"], ["100"])

    def test_fetch_entries_reads_every_page_without_omitting_results(self):
        entries = [make_entry(i) for i in range(5)]
        requested_starts = []

        def fake_fetch(url, category):
            start = int(parse_qs(urlparse(url).query)["start"][0])
            requested_starts.append(start)
            page = entries[start:start + 2]
            return SimpleNamespace(
                entries=page,
                feed={"opensearch_totalresults": "5"},
            )

        with (
            patch.object(arxiv_digest, "CATEGORIES", ["cond-mat.mtrl-sci"]),
            patch.object(arxiv_digest, "ARXIV_API_MAX_RESULTS", 2),
            patch.object(arxiv_digest, "ARXIV_REQUEST_DELAY", 0),
            patch.object(arxiv_digest, "_fetch_feed", side_effect=fake_fetch),
            patch.object(arxiv_digest.time, "sleep") as sleep,
        ):
            papers = arxiv_digest.fetch_entries(date(2026, 8, 6))

        self.assertEqual(requested_starts, [0, 2, 4])
        self.assertEqual(len(papers), 5)
        self.assertEqual(sleep.call_count, 2)

    def test_empty_page_before_reported_total_is_an_error(self):
        feed = SimpleNamespace(
            entries=[],
            feed={"opensearch_totalresults": "3"},
        )
        with (
            patch.object(arxiv_digest, "CATEGORIES", ["cond-mat.mtrl-sci"]),
            patch.object(arxiv_digest, "_fetch_feed", return_value=feed),
        ):
            with self.assertRaises(arxiv_digest.ArxivFeedError):
                arxiv_digest.fetch_entries(date(2026, 8, 6))

    def test_missing_total_metadata_still_follows_full_pages(self):
        entries = [make_entry(i) for i in range(3)]
        requested_starts = []

        def fake_fetch(url, category):
            start = int(parse_qs(urlparse(url).query)["start"][0])
            requested_starts.append(start)
            return SimpleNamespace(entries=entries[start:start + 2], feed={})

        with (
            patch.object(arxiv_digest, "CATEGORIES", ["cond-mat.mtrl-sci"]),
            patch.object(arxiv_digest, "ARXIV_API_MAX_RESULTS", 2),
            patch.object(arxiv_digest, "ARXIV_REQUEST_DELAY", 0),
            patch.object(arxiv_digest, "_fetch_feed", side_effect=fake_fetch),
            patch.object(arxiv_digest.time, "sleep"),
        ):
            papers = arxiv_digest.fetch_entries(date(2026, 8, 6))

        self.assertEqual(requested_starts, [0, 2])
        self.assertEqual(len(papers), 3)


if __name__ == "__main__":
    unittest.main()
