"""Public Vercel source reuse and response-cache boundaries; no network calls."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "vercel-api/api" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Response:
    def __init__(self, payload=None, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {"ETag": '"published-v1"'}
        self.payload = payload

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def invoke(module, path):
    request = module.handler.__new__(module.handler)
    request.path = path
    request.wfile = io.BytesIO()
    request.headers_seen = {}
    request.send_response = lambda code: setattr(request, "status_seen", code)
    request.send_header = lambda key, value: request.headers_seen.__setitem__(key, value)
    request.end_headers = lambda: None
    request.do_GET()
    return request.status_seen, request.headers_seen, json.loads(request.wfile.getvalue())


class PublicSourceCacheTests(unittest.TestCase):
    def setUp(self):
        self.financials = load("us_financials")
        self.doc = {"stocks": [{"ticker": "AAPL", "value": 1}, {"ticker": "MSFT", "value": 2}],
                    "_meta": {"generated_at": "2026-10-14T12:00:00Z"}}

    def test_financial_repeat_and_expiry_refresh_changed_payload(self):
        module, now = self.financials, [0]
        with patch.object(module.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(module.requests, "get", side_effect=[Response({"as_of": "old"}), Response({"as_of": "new"})]) as get:
            self.assertEqual(module._fetch_json("AAPL.json"), ({"as_of": "old"}, 200))
            self.assertEqual(module._fetch_json("AAPL.json"), ({"as_of": "old"}, 200))
            self.assertEqual(get.call_count, 1)
            now[0] = module.SOURCE_CACHE_TTL + 1
            self.assertEqual(module._fetch_json("AAPL.json"), ({"as_of": "new"}, 200))
        self.assertEqual(get.call_count, 2)
        self.assertNotIn("?", get.call_args.args[0])
        self.assertIn("If-None-Match", get.call_args.kwargs["headers"])

    def test_financial_conditional_304_keeps_original_date(self):
        module, now = self.financials, [0]
        with patch.object(module.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(module.requests, "get", side_effect=[Response({"as_of": "original"}), Response(ValueError("no body"), 304)]):
            module._fetch_json("AAPL.json")
            now[0] = module.SOURCE_CACHE_TTL + 1
            self.assertEqual(module._fetch_json("AAPL.json"), ({"as_of": "original"}, 200))

    def test_financial_failures_not_cached_and_recovery(self):
        module = self.financials
        with patch.object(module.requests, "get", side_effect=[Response(None, 404), Response(None, 503), Response(ValueError("bad JSON")), Response({"as_of": "ok"})]) as get:
            self.assertEqual(module._fetch_json("AAPL.json"), (None, 404))
            self.assertEqual(module._fetch_json("AAPL.json"), (None, 503))
            self.assertEqual(module._fetch_json("AAPL.json"), (None, 503))
            self.assertEqual(module._fetch_json("AAPL.json"), ({"as_of": "ok"}, 200))
        self.assertEqual(get.call_count, 4)

    def test_financial_cache_is_bounded_across_tickers(self):
        module = self.financials
        with patch.object(module.requests, "get", return_value=Response({"as_of": "original"})):
            for index in range(module.SOURCE_CACHE_LIMIT + 10):
                module._fetch_json(f"T{index}.json")
        self.assertEqual(len(module._SOURCE_CACHE), module.SOURCE_CACHE_LIMIT)
        self.assertFalse(any(url.endswith("/T0.json") for url in module._SOURCE_CACHE))

    def test_financial_concurrent_requests_download_once(self):
        module = self.financials
        entered, release = threading.Event(), threading.Event()
        def get(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return Response({"as_of": "original"})
        with patch.object(module.requests, "get", side_effect=get) as network, ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(module._fetch_json, "AAPL.json") for _ in range(8)]
            self.assertTrue(entered.wait(2))
            release.set()
            results = [future.result(timeout=2) for future in futures]
        self.assertEqual(network.call_count, 1)
        self.assertTrue(all(result == ({"as_of": "original"}, 200) for result in results))

    def test_financial_response_success_and_missing_boundaries(self):
        module = self.financials
        with patch.object(module.requests, "get", return_value=Response({"ticker": "AAPL", "as_of": "original"})):
            code, headers, body = invoke(module, "/api/us_financials?ticker=AAPL")
        self.assertEqual((code, body["as_of"]), (200, "original"))
        self.assertIn("s-maxage=300", headers["Cache-Control"])
        with patch.object(module.requests, "get", return_value=Response(None, 404)):
            code, headers, body = invoke(module, "/api/us_financials?ticker=MSFT")
        self.assertEqual((code, headers["Cache-Control"], body["status"]), (404, "no-store", "not_found"))

    def test_financial_stripe_collision_shares_wait_and_network_budget(self):
        module = self.financials
        seen, pair = {}, None
        for index in range(100):
            filename = f"T{index}.json"
            stripe = hash(f"{module._source_base()}/{filename}") % len(module._SOURCE_LOCKS)
            if stripe in seen:
                pair = seen[stripe], filename
                break
            seen[stripe] = filename
        self.assertIsNotNone(pair)
        entered = threading.Event()
        def slow_failure(*args, **kwargs):
            entered.set()
            time.sleep(kwargs["timeout"])
            raise module.requests.Timeout("simulated source timeout")
        def timed(filename):
            start = time.monotonic()
            value = module._fetch_json(filename)
            return time.monotonic() - start, value
        with patch.object(module.requests, "get", side_effect=slow_failure), ThreadPoolExecutor(max_workers=2) as pool:
            owner = pool.submit(timed, pair[0])
            self.assertTrue(entered.wait(1))
            waiter = pool.submit(timed, pair[1])
            results = [future.result(timeout=10) for future in (owner, waiter)]
        for duration, result in results:
            self.assertLess(duration, 5.0)
            self.assertEqual(result, (None, 503))
        self.assertEqual(len(module._SOURCE_CACHE), 0)
        with patch.object(module.requests, "get", return_value=Response(self.doc)):
            self.assertEqual(module._fetch_json(pair[1]), (self.doc, 200))


if __name__ == "__main__":
    unittest.main()
