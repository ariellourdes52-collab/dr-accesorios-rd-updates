"""Offline coverage for DR Audio's shared Blogger feed and rate limit."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generate_shared_dr_audio as audio


def entry(i):
    return {"title": {"$t": f"News {i}"}, "content": {"$t": "<p>Article body</p>"},
            "link": [{"rel": "alternate", "href": f"https://example.com/{i}"}]}


def page(start, size):
    response = Mock(status_code=200)
    response.json.return_value = {"feed": {"entry": [entry(i) for i in range(start, start + size)]}}
    return response


class BloggerFeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "github-output"
        env = patch.dict(os.environ, {"DR_AUDIO_BLOGGER_STATE_DIR": str(self.root),
                                      "GITHUB_OUTPUT": str(self.output)})
        env.start()
        self.addCleanup(env.stop)

    @patch.object(audio.requests, "get")
    def test_recent_fetch_is_one_page_and_shared(self, get):
        get.return_value = page(1, 20)
        esp = audio.parse_feed(20)
        eng = audio.parse_feed(20)
        self.assertEqual(esp, eng)
        self.assertEqual(len(esp), 20)
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs["params"]["max-results"], 20)
        self.assertNotIn("Cache-Control", get.call_args.kwargs["headers"])

    @patch.object(audio.requests, "get")
    def test_stale_snapshot_is_not_used(self, get):
        with patch.object(audio.time, "time", return_value=5000):
            get.return_value = page(1, 20)
            audio.parse_feed(20)
        with patch.object(audio.time, "time", return_value=5301):
            get.return_value = page(21, 20)
            self.assertEqual(audio.parse_feed(20)[0]["title"], "News 21")
        self.assertEqual(get.call_count, 2)

    @patch.object(audio.requests, "get")
    def test_historical_still_paginates(self, get):
        get.side_effect = [page(1, 20), page(1, 50), page(51, 10)]
        audio.parse_feed(20)
        self.assertEqual(len(audio.parse_feed(500)), 60)
        self.assertEqual([c.kwargs["params"]["start-index"] for c in get.call_args_list],
                         [1, 1, 51])

    @patch.object(audio.requests, "get")
    def test_429_honors_retry_after_and_blocks_both_scans(self, get):
        with patch.object(audio.time, "time", return_value=5000):
            get.return_value = Mock(status_code=429, headers={"Retry-After": "1800"})
            with self.assertRaises(audio.BloggerFeedDeferred) as caught:
                audio.parse_feed(20)
            audio.report_blogger_deferred(caught.exception)
        self.assertEqual(audio.read_blogger_state(self.root / "cooldown.json")["until"], 6800)
        self.assertIn("blogger_deferred=true", self.output.read_text())
        with patch.object(audio.time, "time", return_value=6799):
            for size in (20, 500):
                with self.assertRaises(audio.BloggerFeedDeferred):
                    audio.parse_feed(size)
        get.assert_called_once()
        with patch.object(audio.time, "time", return_value=6801):
            get.return_value = page(1, 20)
            self.assertEqual(len(audio.parse_feed(20)), 20)

    def test_retry_after_http_date_and_fallback(self):
        self.assertEqual(audio.blogger_retry_until("Thu, 01 Jan 1970 01:00:00 GMT", 0), 3600)
        self.assertEqual(audio.blogger_retry_until("invalid", 0), 900)

    def test_spanish_deferred_does_not_load_or_write_catalog(self):
        output = self.root / "es"
        with (patch.dict(os.environ, {"GEMINI_API_KEY_DR_AUDIO": "offline",
                                      "DR_AUDIO_CHUNK_CACHE_DIR": str(self.root / "chunks")}),
              patch.object(sys, "argv", ["es", "--output", str(output)]),
              patch.object(audio, "parse_feed", side_effect=audio.BloggerFeedDeferred("429")),
              patch.object(audio, "load_live_index") as live):
            audio.main()
        live.assert_not_called()
        self.assertFalse((output / "dr-audio/index.json").exists())
        self.assertIn("blogger_deferred=true", self.output.read_text())

    def test_english_deferred_cannot_publish_a_restored_index(self):
        import generate_dr_audio_english as en
        output = self.root / "en"
        index = output / "dr-audio/index.json"
        index.parent.mkdir(parents=True)
        index.write_text("old release")
        with (patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main",
                                      "EVENT_NAME": "schedule"}),
              patch.object(sys, "argv", ["en", "--mode", "generate", "--output", str(output)]),
              patch.object(en, "english_quota_blocked_until", return_value=None),
              patch.object(en, "load_live_index", return_value={"entries": [{}]}),
              patch.object(en, "load_english_index", return_value={"entries": []}),
              patch.object(en, "parse_feed", side_effect=audio.BloggerFeedDeferred("429")),
              patch.object(en.genai, "Client") as client):
            en.main()
        client.assert_not_called()
        self.assertFalse(index.exists())
        self.assertIn("blogger_deferred=true", self.output.read_text())
