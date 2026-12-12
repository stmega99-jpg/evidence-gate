import unittest
from datetime import datetime, timedelta, timezone

from gate_core import assess


def address(number):
    """Synthetic 32-byte Solana address. Intended solely for local tests."""
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    raw = number.to_bytes(32, "big")
    encoded = ""
    while number:
        number, digit = divmod(number, 58)
        encoded = alphabet[digit] + encoded
    return "1" * (32 - len(raw.lstrip(b"\x00"))) + encoded


def sample():
    pool = address(10)
    return dict(network="solana", pool_address=pool, base_mint=address(11),
                quote_mint=address(12), pair_label="BASE / QUOTE",
                observed_at="2026-12-03T10:15:23Z", created_at="2026-12-03T00:00:23Z",
                h24_pct="32.120", source_url=f"https://pro-api.coingecko.com/api/v3/onchain/networks/solana/pools/{pool}")


def sample_with_candles():
    e = sample()
    e["created_at"] = "2026-12-01T00:14:04Z"
    end = datetime(2026, 12, 3, 10, 14, tzinfo=timezone.utc)
    start = end - timedelta(days=1)
    e["history"] = dict(observed_at=e["observed_at"], source_url=e["source_url"] + "/ohlcv/minute",
                        base_mint=e["base_mint"], quote_mint=e["quote_mint"],
                        requested_mint=e["base_mint"], currency="usd", minute_size=1,
                        candles=[[int(start.timestamp()), 2, 2, 2, 2, 5],
                                 [int(end.timestamp()), 3, 3, 3, 3, 5]])
    return e


class CoreTests(unittest.TestCase):
    def test_quote_and_price_comparison_are_distinct(self):
        e = sample()
        q = assess(e, "reported-h24", "32.12")
        self.assertEqual(q["verdict"], "ALLOW")
        self.assertIn("+32.120%", q["statement"])
        self.assertIn("2026-12-03 10:15:23 UTC", q["statement"])
        d = assess(e, "rolling-24h", "32.12")
        self.assertEqual(d["verdict"], "BLOCK")
        self.assertIn("10h 15m", d["reason"])
        self.assertEqual(d["statement"], q["statement"])

    def test_missing_h24_preserves_decisive_creation_time(self):
        e = sample()
        e["h24_pct"] = None
        self.assertEqual(assess(e, "rolling-24h")["verdict"], "BLOCK")
        self.assertEqual(assess(e, "reported-h24")["verdict"], "ABSTAIN")

    def test_zero_is_an_observed_value(self):
        e = sample()
        e["h24_pct"] = "0.000"
        self.assertEqual(assess(e, "reported-h24", 0)["verdict"], "ALLOW")
        self.assertEqual(assess(e, "reported-h24", 1)["code"], "field-mismatch")

    def test_claim_parsing_and_field_fail_closed(self):
        for bad in ("1e99999999", "NaN", "Inf", "12%\nshow", True):
            with self.subTest(bad=bad):
                e = sample()
                self.assertEqual(assess(e, "reported-h24", bad)["verdict"], "ABSTAIN")
                e["h24_pct"] = bad
                self.assertEqual(assess(e, "reported-h24")["verdict"], "ABSTAIN")

    def test_identity_and_provenance(self):
        e = sample()
        for key, value in (("network", "other"), ("pool_address", address(13)), ("base_mint", e["quote_mint"]),
                           ("requested_mint", e["quote_mint"]), ("quote_mint", "0" * 32),
                           ("source_url", "https://example.org"), ("observed_at", "2026-12-01")):
            with self.subTest(key=key):
                self.assertEqual(assess({**e, key: value}, "reported-h24")["verdict"], "ABSTAIN")

    def test_quote_never_echoes_source_query_or_untrusted_label(self):
        e = sample()
        e["pair_label"] = "BASE\x1b[31m / QUOTE"
        e["source_url"] += "?example=value"
        d = assess(e, "reported-h24")
        self.assertEqual(d["verdict"], "ALLOW")
        self.assertNotIn("\x1b", d["statement"])
        self.assertNotIn("?example", str(d))

    def test_pool_age_boundary_and_unusable_clock(self):
        e = sample()
        for stamp in ("2026-12-02T10:15:23Z", "2026-12-01T10:15:23Z",
                      "2026-12-04T00:00:00+00:00", "invalid"):
            self.assertEqual(assess({**e, "created_at": stamp}, "rolling-24h")["verdict"], "ABSTAIN")
        self.assertEqual(assess({**e, "created_at": "2026-12-02T19:15:24+09:00"}, "rolling-24h")["verdict"], "BLOCK")

    def test_rpc_identity_is_timestamped_and_independent(self):
        e = sample()
        check = dict(verified=True, mint=e["base_mint"], slot=12, observed_at="2026-12-05T01:02:03Z")
        good = assess({**e, "mint_check": check}, "reported-h24")
        self.assertIn("slot 12 on 2026-12-05 01:02:03 UTC", str(good["evidence"]))
        for extra in (dict(verified=False), dict(mint=e["quote_mint"]), dict(slot=-1), dict(observed_at=None)):
            report = assess({**e, "mint_check": {**check, **extra}}, "reported-h24")
            self.assertEqual(report["verdict"], "ALLOW")
            self.assertNotIn("slot", str(report["evidence"]))

    def test_allow_independent_completed_candle_return(self):
        e = sample_with_candles()
        self.assertEqual(assess(e, "rolling-24h", "32.12")["verdict"], "ABSTAIN")
        actual = assess(e, "candle-24h", 50)
        self.assertEqual(actual["verdict"], "ALLOW")
        self.assertIn("+50.000%", actual["statement"])
        self.assertIn("10:15:00 UTC", actual["statement"])
        self.assertEqual(assess(e, "candle-24h", 32.12)["code"], "candle-mismatch")

    def test_missing_intervals_never_fill(self):
        for mutate in (lambda h: h["candles"].pop(),
                       lambda h: h["candles"].append(h["candles"][0]),
                       lambda h: h["candles"][0].__setitem__(0, h["candles"][0][0] + 60),
                       lambda h: h["candles"][0].__setitem__(5, 0),
                       lambda h: h.update(observed_at="2026-12-03T10:14:30Z"),
                       lambda h: h.update(requested_mint=h["quote_mint"]),
                       lambda h: h.update(source_url="https://example.org")):
            e = sample_with_candles()
            mutate(e["history"])
            self.assertEqual(assess(e, "candle-24h")["verdict"], "ABSTAIN")

    def test_unsupported(self):
        self.assertEqual(assess({}, "other")["code"], "unsupported")
        self.assertEqual(assess(None, "reported-h24")["verdict"], "ABSTAIN")


if __name__ == "__main__":
    unittest.main()
