from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from lean_proof_harness import __main__ as cli
from lean_proof_harness import parallel_mcp, scout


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
        result = subprocess.run([sys.executable, "-m", "lean_proof_harness", "queue", "--db", str(self.db), *args],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout if expected == 0 else result.stderr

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

    def test_free_search_and_fetch_without_a_key(self):
        def response(result=None, ident=None, *, event_stream=False, session=None):
            data = json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}).encode()
            if event_stream:
                data = b": keep alive\r\ndata: " + data + b"\r\n\r\n"
            incoming = BytesIO(data)
            incoming.headers = Message()
            incoming.headers["Content-Type"] = "text/event-stream" if event_stream else "application/json"
            if session:
                incoming.headers["Mcp-Session-Id"] = session
            return incoming

        def exchange(tool_result, session):
            return [
                response({"protocolVersion": "2025-06-18"}, 1, event_stream=True, session=session),
                response(),
                response({"structuredContent": tool_result}, 2),
                response(),
            ]

        search = {"search_id": "mcp_search", "results": [{"url": self.url, "excerpts": ["initial"]}]}
        extract = {"extract_id": "mcp_fetch", "results": [{"url": self.url, "excerpts": ["full context"]}]}
        with patch.dict(os.environ, {"PARALLEL_API_KEY": ""}), patch.object(scout, "build_opener") as opener:
            opener.return_value.open.side_effect = exchange(search, "one") + exchange(extract, "two")
            self.call(*self.search_args)
            self.call("scout", "extract", str(self.search), "1", "--output", str(self.extracted))
            requests = [item.args[0] for item in opener.return_value.open.call_args_list]

        for offset, session, name in ((0, "one", "web_search"), (4, "two", "web_fetch")):
            start, notify, call, close = requests[offset:offset + 4]
            self.assertEqual([request.full_url for request in (start, notify, call, close)], [parallel_mcp.URL] * 4)
            self.assertEqual(json.loads(start.data)["method"], "initialize")
            self.assertEqual(json.loads(notify.data)["method"], "notifications/initialized")
            self.assertEqual(json.loads(call.data)["params"]["name"], name)
            self.assertEqual(call.get_header("Mcp-session-id"), session)
            self.assertEqual(call.get_header("Mcp-protocol-version"), "2025-06-18")
            self.assertIsNone(call.get_header("X-api-key"))
            self.assertIsNone(call.get_header("Authorization"))
            self.assertEqual(close.get_method(), "DELETE")
        fetched = json.loads(requests[6].data)["params"]["arguments"]
        self.assertEqual(fetched["urls"], [self.url])
        self.assertEqual(fetched["search_queries"], ["target Lean proof", "proof transfer"])
        evidence = json.loads(self.extracted.read_text())
        self.assertEqual(evidence["transport"], "mcp")
        self.assertTrue(evidence["sources"][0]["extracted"])
        self.assertEqual(evidence["sources"][0]["excerpt"], "full context")

    def test_free_limit_points_to_platform_without_switching_to_paid_search(self):
        error = HTTPError(parallel_mcp.URL, 429, "rate limit", None, None)
        with patch.dict(os.environ, {"PARALLEL_API_KEY": ""}), patch.object(scout, "build_opener") as opener:
            opener.return_value.open.side_effect = error
            result = self.call(*self.search_args, expected=1)
            self.assertIn("free rate limit", result)
            self.assertIn("https://platform.parallel.ai", result)
            opener.return_value.open.assert_called_once()
        self.assertFalse(self.search.exists())

    def test_keyed_rate_limit_does_not_switch_to_the_free_route(self):
        error = HTTPError("https://api.parallel.ai/v1/search", 429, "rate limit", None, None)
        with patch.dict(os.environ, {"PARALLEL_API_KEY": "test-key"}), patch.object(scout, "build_opener") as opener:
            opener.return_value.open.side_effect = error
            result = self.call(*self.search_args, expected=1)
            self.assertIn("429", result)
            self.assertNotIn("test-key", result)
            sent = opener.return_value.open.call_args.args[0]
            self.assertEqual(sent.get_header("X-api-key"), "test-key")
            self.assertEqual(sent.get_method(), "POST")
            opener.return_value.open.assert_called_once()
        self.assertFalse(self.search.exists())
