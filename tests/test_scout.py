from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from lean_proof_harness import __main__ as cli
from lean_proof_harness import scout


class ScoutTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.target = self.root / "target.txt"
        self.target.write_text("theorem target : True\n")
        self.db = self.root / "queue.sqlite3"
        self.search = self.root / "search.json"
        self.extracted = self.root / "extract.json"
        self.review = self.root / "review.json"
        self.url = "https://example.org/paper"
        self.search_args = (
            "scout", "search", "target", "--statement", str(self.target), "--ref", "pinned-revision",
            "--query", "proof transfer", "--output", str(self.search),
        )

    def call(self, *args, expected=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        self.assertEqual(code, expected, out.getvalue() + err.getvalue())
        return out.getvalue() if code == 0 else err.getvalue()

    def queue(self, *args, expected=0):
        with patch("os.umask"):
            return self.call("queue", "--db", str(self.db), *args, expected=expected)

    def test_search_extract_review_and_worker_handoff(self):
        response = {"search_id": "search_demo", "results": [
            {"url": self.url, "title": "Paper", "excerpts": ["first excerpt"]},
            {"url": self.url + "#section", "excerpts": ["duplicate"]},
            {"url": "https://github.com/lefttosolve2/open-math-agents/pull/42", "excerpts": ["a claim"]},
            {"url": "https://raw.githubusercontent.com/GuillaumeBAUD-coder/open-math-agents/main/a",
             "excerpts": ["a proof"]},
            {"url": "https://example.org/other", "excerpts": ["other excerpt"]},
        ]}
        with patch.object(scout, "request", return_value=response) as request:
            self.call(*self.search_args)
            endpoint, payload = request.call_args.args
            self.assertEqual(endpoint, "search")
            self.assertEqual(payload["search_queries"], ["target Lean proof", "proof transfer"])
            self.assertIn(self.target.read_text(), payload["objective"])
            self.assertIn("output already exists", self.call(*self.search_args, expected=1))
            request.assert_called_once()
        evidence = json.loads(self.search.read_text())
        self.assertEqual([source["number"] for source in evidence["sources"]], [1, 2])

        response = {"extract_id": "extract_demo", "results": [
            {"url": self.url, "title": "Paper", "excerpts": ["longer excerpt"]},
        ]}
        with patch.object(scout, "request", return_value=response) as request:
            self.call("scout", "extract", str(self.search), "1", "2", "--output", str(self.extracted))
            endpoint, payload = request.call_args.args
            self.assertEqual(endpoint, "extract")
            self.assertEqual(payload["urls"], [self.url, "https://example.org/other"])
        sources = json.loads(self.extracted.read_text())["sources"]
        self.assertEqual(sources[0]["excerpt"], "longer excerpt")
        self.assertTrue(sources[0]["extracted"])
        self.assertEqual(sources[1]["excerpt"], "other excerpt")
        self.assertFalse(sources[1]["extracted"])

        review_args = (
            "scout", "review", str(self.extracted), "1", "--citation", "Paper, theorem 1",
            "--applies", "Covers the exact conclusion", "--gap", "Check the import",
            "--output", str(self.review),
        )
        offer_args = (
            "--brief", str(self.target), "--lane", "points", "--points", "20",
            "--price-source", str(self.search), "--p-route", "0.5", "--p-first", "0.5",
            "--write", "10", "--verify", "5", "--basis", "Reviewed theorem",
            "--scout-review", str(self.review),
        )
        self.call(*review_args, "--status", "partial")
        self.assertIn("marked ready", self.queue("offer", "target", *offer_args, expected=1))
        self.review.unlink()
        self.call(*review_args, "--status", "ready", "--next", "Try theorem one")
        self.assertIn("exact target", self.queue("offer", "target.other", *offer_args, expected=1))
        self.queue("offer", "target", *offer_args)
        self.target.write_text("theorem target : False\n")
        self.assertIn("exact target", self.queue("offer", "target", *offer_args, expected=1))
        self.assertIn("status missing", self.queue("assign", "target", "worker", "--budget", "10", expected=1))
        self.queue("competition", "target", "--clear", "--source", str(self.search))
        self.queue("assign", "target", "worker", "--budget", "10")
        prompt = self.queue("prompt", "target")
        self.assertIn("Try theorem one", prompt)
        self.assertIn("prior-art.txt", prompt)
        inbox = self.root / "worker-inbox" / "target" / "1"
        self.assertIn("Paper, theorem 1", (inbox / "prior-art.txt").read_text())
        self.assertEqual((inbox / "target.txt").read_text(), "theorem target : True\n")

    def test_missing_key_and_rate_limit_leave_no_evidence(self):
        with patch.dict(os.environ, {"PARALLEL_API_KEY": ""}):
            self.assertIn("set PARALLEL_API_KEY", self.call(*self.search_args, expected=1))
        error = HTTPError("https://api.parallel.ai/v1/search", 429, "rate limit", None, None)
        with patch.dict(os.environ, {"PARALLEL_API_KEY": "test-key"}), patch.object(scout, "build_opener") as opener:
            opener.return_value.open.side_effect = error
            result = self.call(*self.search_args, expected=1)
            self.assertIn("429", result)
            self.assertNotIn("test-key", result)
            sent = opener.return_value.open.call_args.args[0]
            self.assertEqual(sent.get_header("X-api-key"), "test-key")
            self.assertEqual(sent.get_method(), "POST")
        self.assertFalse(self.search.exists())
