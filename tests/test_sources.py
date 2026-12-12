import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import gate_sources as sources


# Generated, inert public key encodings used only with mocked HTTP responses.
POOL, BASE, QUOTE = ("1" * 31 + c for c in ("2", "3", "4"))
NOW = "2026-01-02T14:00:00Z"
EPOCH = 1767362400  # 2026-01-02 14:00:00 UTC


def pool_response():
    return {"data": {"type": "pool", "id": "solana_" + POOL, "attributes": {
        "address": POOL, "name": "Sample / Sample", "pool_created_at": "2026-01-02T13:05:00Z",
        "price_change_percentage": {"h24": "12.345"}},
        "relationships": {side: {"data": {"id": "solana_" + mint, "type": "token"}}
                          for side, mint in (("base_token", BASE), ("quote_token", QUOTE))}}}


def history_response(bars=None):
    return {"data": {"attributes": {"ohlcv_list": [] if bars is None else bars}},
            "meta": {"base": {"address": BASE}, "quote": {"address": QUOTE}}}


def evidence():
    with patch.object(sources, "_coingecko", return_value=pool_response()), patch.object(sources, "_utc_now", return_value=NOW):
        return sources.get_pool(POOL)


def rpc_response(value):
    return {"jsonrpc": "2.0", "id": 1, "result": {"context": {"slot": 20}, "value": value}}


class SourceTests(unittest.TestCase):
    def test_credential_only_sent_to_official_endpoint(self):
        observed = []
        def capture(request):
            observed.append((request.full_url, dict(request.header_items())))
            return {}
        with patch.object(sources, "_api_key", return_value="sample-key"), patch.object(sources, "_read_json", side_effect=capture):
            sources._coingecko(sources.API + POOL)
            for bad in ("https://example.test/api", "http://pro-api.coingecko.com/", "https://pro-api.coingecko.com.example.test/"):
                with self.assertRaises(sources.SourceError):
                    sources._coingecko(bad)
        self.assertEqual(len(observed), 1)
        url, headers = observed[0]
        self.assertNotIn("sample-key", url)
        self.assertEqual(headers.get("X-cg-pro-api-key"), "sample-key")
        self.assertIsNone(sources.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.test"))

    def test_key_sources(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"USERPROFILE": folder}, clear=True):
            with self.assertRaises(sources.SourceError):
                sources._api_key()
            (Path(folder) / "coingecko-longtail.env").write_text(
                "# sample\nOTHER=ignored\nexport COINGECKO_API_KEY = 'sample-key' # notes\n", encoding="utf-8-sig")
            self.assertEqual(sources._api_key(), "sample-key")
            os.environ["COINGECKO_API_KEY"] = "env-sample"
            self.assertEqual(sources._api_key(), "env-sample")
            os.environ["COINGECKO_API_KEY"] = "bad\r\nheader"
            with self.assertRaises(sources.SourceError):
                sources._api_key()

    def test_transport_failures_do_not_echo_server_content(self):
        opener = Mock()
        cases = ((HTTPError("https://example.test", 429, "sample-private", {}, None), "HTTP 429"),
                 (HTTPError("https://example.test", 404, "sample-private", {}, None), "HTTP 404"),
                 (URLError("sample-private"), "Network request failed"))
        with patch.object(sources, "build_opener", return_value=opener):
            for error, expected in cases:
                opener.open.side_effect = error
                with self.assertRaises(sources.SourceError) as caught:
                    sources._read_json(object())
                self.assertEqual(str(caught.exception), expected)

    def test_binds_returned_pool_and_token_sides(self):
        ev = evidence()
        self.assertEqual((ev["base_mint"], ev["quote_mint"], ev["h24_pct"], ev["errors"]),
                         (BASE, QUOTE, "12.345", []))
        for mutation in ("wrong_pool", "wrong_network"):
            payload = pool_response()
            if mutation == "wrong_pool":
                payload["data"]["attributes"]["address"] = QUOTE
            else:
                payload["data"]["relationships"]["base_token"]["data"]["id"] = "eth_" + BASE
            with patch.object(sources, "_coingecko", return_value=payload):
                ev = sources.get_pool(POOL)
                self.assertIsNone(ev["h24_pct"])
                self.assertTrue(ev["errors"])
        with patch.object(sources, "_coingecko") as transport:
            for invalid in ("x", "z" * 44, POOL + "/notes", "1" * 45):
                self.assertTrue(sources.get_pool(invalid)["errors"])
            transport.assert_not_called()

    def test_missing_zero_and_bad_date(self):
        response = pool_response()
        attrs = response["data"]["attributes"]
        attrs["pool_created_at"] = None
        for value, expected in ((0, "0"), (None, None), ("", None), ("NaN", None), ("0.00", "0.00")):
            attrs["price_change_percentage"]["h24"] = value
            with patch.object(sources, "_coingecko", return_value=response):
                ev = sources.get_pool(POOL)
            self.assertEqual(ev["h24_pct"], expected)
            self.assertIsNone(ev["created_at"])
            self.assertTrue(ev["errors"])

    def test_history_attribution_and_unfilled_intervals(self):
        ev = evidence()
        bars = [[EPOCH - 60, 1, 1, 1, 1, 2], [EPOCH - 240, 1, 1, 1, 1, 2]]
        with patch.object(sources, "_coingecko", return_value=history_response(bars)):
            self.assertIs(sources.add_history(ev), ev)
        h = ev["history"]
        self.assertEqual(h["oldest_at"], "2026-01-02T13:56:00Z")
        self.assertEqual((h["minute_size"], h["count"], h["at_or_before_cutoff"]), (1, 2, 0))
        for param in ("include_empty_intervals=false", "currency=usd", "before_timestamp=", "token=" + BASE):
            self.assertIn(param, h["source_url"])
        ev["created_at"] = "2024-01-01T00:00:00Z"
        with patch.object(sources, "_coingecko", return_value=history_response()):
            sources.add_history(ev)
        self.assertEqual(ev["history"]["minute_size"], 5)
        self.assertEqual(ev["history"]["count"], 0)
        self.assertIsNone(ev["history"]["oldest_at"])

    def test_rejects_history_with_wrong_sides_or_malformed_buckets(self):
        ev = evidence()
        payload = history_response()
        payload["meta"]["base"]["address"] = QUOTE
        for bad in (payload, history_response([[EPOCH, 1]]),
                    history_response([[EPOCH + 60, 1, 1, 1, 1, 1]]),
                    history_response([[EPOCH, 1, 1, 1, 1, "NaN"]])):
            with patch.object(sources, "_coingecko", return_value=bad):
                self.assertIsNone(sources.add_history(ev)["history"])
                self.assertTrue(ev["errors"])

    def test_rpc_requires_correct_owner_type_and_commitment(self):
        ev = evidence()
        for owner, parser in sources.PROGRAMS.items():
            for account_type, expected in (("mint", True), ("account", False)):
                value = {"owner": owner, "data": {"program": parser, "parsed": {
                    "type": account_type, "info": {"isInitialized": True}}}}
                with patch.object(sources, "_read_json", return_value=rpc_response(value)) as transport:
                    check = sources.add_mint_check(ev)["mint_check"]
                    self.assertIs(check["verified"], expected)
                    self.assertEqual(check["mint"], BASE)
                    request = transport.call_args.args[0]
                    self.assertEqual(request.full_url, sources.RPC)
                    self.assertNotIn("X-cg-pro-api-key", dict(request.header_items()))
                    self.assertEqual(json.loads(request.data)["params"], [BASE, {"commitment": "finalized", "encoding": "jsonParsed"}])

    def test_rpc_distinguishes_null_and_unknown(self):
        ev = evidence()
        with patch.object(sources, "_read_json", return_value=rpc_response(None)):
            self.assertFalse(sources.add_mint_check(ev)["mint_check"]["verified"])
        owner = next(iter(sources.PROGRAMS))
        for result in (rpc_response({"owner": owner, "data": ["AA==", "base64"]}),
                       {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603}}):
            with patch.object(sources, "_read_json", return_value=result):
                self.assertIsNone(sources.add_mint_check(ev)["mint_check"])
                self.assertTrue(ev["errors"])


if __name__ == "__main__":
    unittest.main()
