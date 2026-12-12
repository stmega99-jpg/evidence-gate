"""Read public Solana pool evidence. Only CoinGecko requests carry the Analyst key."""

import json
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


API = "https://pro-api.coingecko.com/api/v3/onchain/networks/solana/pools/"
RPC = "https://api.mainnet.solana.com"
PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA": "spl-token",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb": "spl-token-2022",
}
BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
MAX_RESPONSE = 2_000_000
KEY_LINE = re.compile(r"^\s*(?:export\s+)?COINGECKO_API_KEY\s*=\s*(.*?)\s*$")


class SourceError(Exception):
    """A diagnostic safe for terminal output and evidence files."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _time(value):
    if not isinstance(value, str):
        raise SourceError("Missing UTC timestamp")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.utcoffset() is None:
            raise ValueError
        return dt.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        raise SourceError("Invalid UTC timestamp") from None


def _address(value):
    """Solana public keys decode to 32 bytes, including leading zeroes."""
    if not isinstance(value, str) or not 32 <= len(value) <= 44:
        raise SourceError("Invalid Solana address")
    number = 0
    for char in value:
        digit = BASE58.find(char)
        if digit < 0:
            raise SourceError("Invalid Solana address")
        number = number * 58 + digit
    if len(value) - len(value.lstrip("1")) + (number.bit_length() + 7) // 8 != 32:
        raise SourceError("Invalid Solana address")
    return value


def _api_key():
    value = os.environ.get("COINGECKO_API_KEY", "").strip()
    profile = os.environ.get("USERPROFILE")
    if not value and profile:
        try:
            with (Path(profile) / "coingecko-longtail.env").open(encoding="utf-8-sig") as stream:
                for line in stream:
                    match = KEY_LINE.fullmatch(line.rstrip("\r\n"))
                    if match:
                        token = match.group(1)
                        quoted = re.fullmatch(r"""(?:"([^"]*)"|'([^']*)')\s*(?:#.*)?""", token)
                        value = next((s for s in quoted.groups() if s is not None), "") if quoted else re.split(r"\s+#", token, maxsplit=1)[0].strip()
                        if value:
                            break
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError):
            raise SourceError("Unable to read the configured CoinGecko key file") from None
    if not value:
        raise SourceError("COINGECKO_API_KEY is missing")
    if not re.fullmatch(r"[!-~]{1,512}", value):
        raise SourceError("Invalid CoinGecko key format")
    return value


def _read_json(request):
    try:
        with build_opener(NoRedirect()).open(request, timeout=12) as response:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise SourceError("Response exceeds size limit")
        return json.loads(raw)
    except HTTPError as exc:
        exc.close()
        raise SourceError(f"HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError):
        raise SourceError("Network request failed") from None
    except (ValueError, UnicodeError):
        raise SourceError("Invalid JSON response") from None


def _coingecko(url):
    if not url.startswith(API):
        raise SourceError("Invalid CoinGecko endpoint")
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "Evidence-Gate/1.0"})
    request.add_unredirected_header("x-cg-pro-api-key", _api_key())
    return _read_json(request)


def _object(value, label):
    if not isinstance(value, dict):
        raise SourceError(f"Missing or malformed {label}")
    return value


def _mint_from_relation(relationships, side):
    relation = _object(relationships.get(side), side)
    data = _object(relation.get("data"), side)
    identifier = data.get("id")
    if data.get("type") != "token" or not isinstance(identifier, str) or not identifier.startswith("solana_"):
        raise SourceError("Unverified Solana token relationship")
    return _address(identifier[7:])


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    raw = str(value)
    if len(raw) > 100 or not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d{1,3})?", raw):
        return None
    try:
        return raw if Decimal(raw).is_finite() else None
    except InvalidOperation:
        return None


def _label(raw):
    if isinstance(raw, str):
        return "".join(c for c in raw if not unicodedata.category(c).startswith("C"))[:100].strip()
    return ""


def get_pool(pool_address):
    """Read pool detail, returning partial evidence with a diagnostic on failure."""
    evidence = {
        "network": "solana", "pool_address": None, "base_mint": None, "quote_mint": None,
        "pair_label": None, "observed_at": None, "created_at": None, "h24_pct": None,
        "source_url": None, "history": None, "mint_check": None, "errors": [],
    }
    try:
        evidence["pool_address"] = _address(pool_address)
        url = API + pool_address + "?include=base_token%2Cquote_token%2Cdex"
        evidence["source_url"] = url
        payload = _object(_coingecko(url), "response")
        data = _object(payload.get("data"), "pool")
        attrs = _object(data.get("attributes"), "pool attributes")
        if (data.get("type"), data.get("id"), attrs.get("address")) != ("pool", "solana_" + pool_address, pool_address):
            raise SourceError("Response pool does not match requested Solana pool")
        rel = _object(data.get("relationships"), "token relationships")
        base, quote = _mint_from_relation(rel, "base_token"), _mint_from_relation(rel, "quote_token")
        if base == quote:
            raise SourceError("Pool returned identical token sides")
        evidence.update(observed_at=_utc_now(), base_mint=base, quote_mint=quote,
                        pair_label=_label(attrs.get("name")) or f"{base[:8]} / {quote[:8]}")
        change = attrs.get("price_change_percentage")
        evidence["h24_pct"] = _number(change.get("h24")) if isinstance(change, dict) else None
        if evidence["h24_pct"] is None:
            evidence["errors"].append("CoinGecko pool: h24 percentage unavailable")
        created = _time(attrs.get("pool_created_at"))
        if created > _time(evidence["observed_at"]):
            raise SourceError("Pool creation timestamp is in the future")
        evidence["created_at"] = created.isoformat().replace("+00:00", "Z")
    except SourceError as exc:
        evidence["errors"].append(f"CoinGecko pool: {exc}")
    return evidence


def _epoch_label(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def add_history(evidence):
    """Match candle metadata to the pool and preserve unfilled USD candle buckets."""
    evidence["history"] = None
    try:
        pool = _address(evidence.get("pool_address"))
        base, quote = _address(evidence.get("base_mint")), _address(evidence.get("quote_mint"))
        observed = _time(evidence.get("observed_at"))
        age = None if not evidence.get("created_at") else observed - _time(evidence["created_at"])
        minutes = 1 if age is not None and timedelta(0) <= age < timedelta(minutes=900) else 5
        query = urlencode({"aggregate": minutes, "limit": 1000, "currency": "usd", "token": base,
                           "before_timestamp": int(observed.timestamp()), "include_empty_intervals": "false"})
        url = f"{API}{pool}/ohlcv/minute?{query}"
        payload = _object(_coingecko(url), "response")
        received = _utc_now()
        meta = _object(payload.get("meta"), "candle metadata")
        if (_object(meta.get("base"), "base token").get("address"),
                _object(meta.get("quote"), "quote token").get("address")) != (base, quote):
            raise SourceError("Candle token sides do not match the pool")
        data = _object(payload.get("data"), "candle data")
        attrs = _object(data.get("attributes"), "candle attributes")
        candles = attrs.get("ohlcv_list")
        if not isinstance(candles, list) or len(candles) > 1000:
            raise SourceError("Invalid candle list")
        cutoff = observed - timedelta(days=1)
        epochs = []
        for bar in candles:
            if not isinstance(bar, list) or len(bar) != 6 or type(bar[0]) is not int:
                raise SourceError("Malformed OHLCV candle")
            if (not 0 <= bar[0] <= observed.timestamp() or bar[0] % (minutes * 60)
                    or any(_number(v) is None for v in bar[1:])
                    or any(Decimal(str(v)) < 0 for v in bar[1:])):
                raise SourceError("Invalid OHLCV values or timestamps")
            epochs.append(bar[0])
        if len(epochs) != len(set(epochs)):
            raise SourceError("Duplicate candle timestamps")
        evidence["history"] = {
            "observed_at": received, "source_url": url, "base_mint": base, "quote_mint": quote,
            "requested_mint": base, "currency": "usd", "minute_size": minutes, "count": len(candles),
            "oldest_at": _epoch_label(min(epochs)) if epochs else None,
            "newest_at": _epoch_label(max(epochs)) if epochs else None,
            "at_or_before_cutoff": sum(t <= cutoff.timestamp() for t in epochs),
            "candles": candles,
        }
    except SourceError as exc:
        evidence["errors"].append(f"CoinGecko history: {exc}")
    return evidence


def add_mint_check(evidence):
    """Independently identify the base mint at a finalized mainnet slot."""
    evidence["mint_check"] = None
    try:
        mint = _address(evidence.get("base_mint"))
        rpc_payload = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                       "params": [mint, {"commitment": "finalized", "encoding": "jsonParsed"}]}
        request = Request(RPC, data=json.dumps(rpc_payload).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        reply = _object(_read_json(request), "RPC response")
        if reply.get("id") != 1 or reply.get("jsonrpc") != "2.0" or "error" in reply:
            raise SourceError("RPC returned an error or unrelated response")
        result = _object(reply.get("result"), "RPC result")
        slot = _object(result.get("context"), "RPC context").get("slot")
        if type(slot) is not int or slot < 0 or "value" not in result:
            raise SourceError("Incomplete RPC account response")
        value = result["value"]
        check = {"verified": False, "mint": mint, "observed_at": _utc_now(), "slot": slot,
                 "source_url": RPC, "program": None, "commitment": "finalized"}
        if value is None:
            check["reason"] = "Account absent at the finalized slot"
        else:
            value = _object(value, "account")
            owner = _address(value.get("owner"))
            check["program"] = owner
            if owner not in PROGRAMS:
                check["reason"] = "Account owned by a different program"
            else:
                parsed_data = _object(value.get("data"), "parsed account data")
                if parsed_data.get("program") != PROGRAMS[owner]:
                    raise SourceError("Token parser and owner do not match")
                parsed = _object(parsed_data.get("parsed"), "parsed token account")
                if parsed.get("type") in ("account", "multisig"):
                    check["reason"] = "Account has a token type other than mint"
                elif parsed.get("type") != "mint":
                    raise SourceError("Unknown parsed token account type")
                else:
                    info = _object(parsed.get("info"), "mint info")
                    initialized = info.get("isInitialized")
                    if type(initialized) is not bool:
                        raise SourceError("Mint initialization state missing")
                    check["verified"] = initialized
                    check["reason"] = "Initialized SPL mint" if initialized else "Uninitialized SPL mint"
        evidence["mint_check"] = check
    except SourceError as exc:
        evidence["errors"].append(f"Solana mint: {exc}")
    return evidence
