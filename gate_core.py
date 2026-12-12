"""Decide whether evidence supports a precisely scoped market claim."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import re
from urllib.parse import urlsplit


_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_KINDS = {"reported-h24", "rolling-24h", "candle-24h"}
_DATE = re.compile(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$")


def _timestamp(value):
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def _utc(value):
    return value.strftime("%Y-%m-%d %H:%M:%S UTC")


def _address(value):
    if not isinstance(value, str) or not 32 <= len(value) <= 44:
        return False
    number = 0
    for char in value:
        if char not in _BASE58:
            return False
        number = number * 58 + _BASE58.index(char)
    leading_zeroes = len(value) - len(value.lstrip("1"))
    return leading_zeroes + (number.bit_length() + 7) // 8 == 32


def _decimal(value):
    raw = str(value) if isinstance(value, (str, int, float, Decimal)) else ""
    if not raw or len(raw) > 90 or not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", raw, re.ASCII):
        return None
    try:
        result = Decimal(raw)
        if result.is_finite() and -100 <= result.as_tuple().exponent <= 100 and result.adjusted() <= 100:
            return result
    except InvalidOperation:
        pass
    return None


def _source(url, endpoint):
    """Bind citations to the selected pool, stripping query parameters."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc not in ("pro-api.coingecko.com", "api.coingecko.com"):
        return None
    if parts.path.rstrip("/") != "/api/v3/onchain/networks/solana/pools/" + endpoint:
        return None
    return f"https://{parts.netloc}{parts.path.rstrip('/')}"


def _result(verdict, code, reason, statement="", refs=()):
    return dict(verdict=verdict, code=code, reason=reason, statement=statement, evidence=list(refs))


def _quote(evidence, time, pct):
    label = evidence.get("pair_label")
    # Symbols can contain arbitrary onchain text. Only use plain display-safe pairs.
    if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9.]{1,20} */ *[A-Za-z0-9.]{1,20}", label):
        label = "the selected Solana pool"
    return f"At {_utc(time)}, CoinGecko reported {pct:+,f}% in the 24h field for {label}."


def _history_refs(h, e):
    if not isinstance(h, dict):
        return []
    path = _source(h.get("source_url"), e["pool_address"] + "/ohlcv/minute")
    observed = _timestamp(h.get("observed_at"))
    sides_match = (h.get("requested_mint") == h.get("base_mint") == e["base_mint"]
                   and h.get("quote_mint") == e["quote_mint"] and h.get("currency") == "usd")
    if not path or not observed or not sides_match:
        return []
    refs = [f"Pool OHLCV (base mint, USD) at {_utc(observed)}: {path}"]
    oldest = _timestamp(h.get("oldest_at"))
    if oldest and oldest <= observed:
        refs.append(f"Oldest returned candle starts {_utc(oldest)}.")
    return refs


def _mint_ref(check, base_mint):
    if not isinstance(check, dict) or check.get("verified") is not True or check.get("mint") != base_mint:
        return []
    slot = check.get("slot")
    observed = _timestamp(check.get("observed_at"))
    if not observed or type(slot) is not int or slot < 0:
        return []
    return [f"Solana RPC confirmed base mint at slot {slot} on {_utc(observed)}."]


def assess(evidence, claim_kind, claimed_pct=None):
    """Judge one claim at the recorded observation time.

    reported-h24 describes a CoinGecko field. rolling-24h asserts an exact
    point-to-point price return. candle-24h compares two completed USD candle
    closes whose bucket starts differ by 24 hours, rounded to 3 decimal places.
    """
    if not isinstance(evidence, dict) or not isinstance(claim_kind, str) or claim_kind not in _KINDS:
        return _result("ABSTAIN", "unsupported", "A supported claim and pool record are required.")
    e = evidence
    pool, base, quote = (e.get(k) for k in ("pool_address", "base_mint", "quote_mint"))
    if (e.get("network") != "solana" or not all(_address(a) for a in (pool, base, quote))
            or len({pool, base, quote}) != 3 or e.get("requested_mint", base) != base):
        return _result("ABSTAIN", "identity", "The selected Solana pool and base/quote mints could not be bound to this claim.")
    source = _source(e.get("source_url"), pool)
    observed = _timestamp(e.get("observed_at"))
    if not source or not observed or observed.year < 2010:
        return _result("ABSTAIN", "provenance", "A matching CoinGecko pool endpoint and UTC observation time are required.")
    refs = [f"CoinGecko pool at {_utc(observed)}: {source}"]
    refs.extend(_mint_ref(e.get("mint_check"), base))
    claimed = _decimal(claimed_pct)
    if claimed is None and claimed_pct is not None:
        return _result("ABSTAIN", "percentage", "The proposed percentage could not be read.", refs=refs)
    displayed = _decimal(e.get("h24_pct"))
    quote_text = _quote(e, observed, displayed) if displayed is not None else ""
    if claim_kind == "reported-h24":
        if displayed is None:
            return _result("ABSTAIN", "no-h24", "The pool response contains no usable 24h percentage.", refs=refs)
        if claimed is not None and displayed != claimed:
            return _result("BLOCK", "field-mismatch", "The proposed percentage differs from the observed field.", quote_text, refs)
        return _result("ALLOW", "field-observed", "The timestamped pool response supports this attributed statement.", quote_text, refs)

    created = _timestamp(e.get("created_at"))
    if not created or created > observed or created.year < 2010:
        return _result("ABSTAIN", "pool-time", "The pool creation time is missing or inconsistent.", quote_text, refs)
    cutoff = observed - timedelta(days=1)
    refs.append(f"24h comparison time: {_utc(cutoff)}; pool created {_utc(created)}.")
    hist = e.get("history")
    hist_refs = _history_refs(hist, e)
    refs.extend(hist_refs)
    if created > cutoff:
        duration = int((observed - created).total_seconds())
        reason = f"The pool was {duration // 3600}h {(duration % 3600) // 60}m old. It did not exist at the 24h comparison time."
        return _result("BLOCK", "pool-too-young", reason, quote_text, refs)
    if not hist_refs:
        return _result("ABSTAIN", "history-needed", "Comparable, identity-checked price history is unavailable.", quote_text, refs)
    if claim_kind == "rolling-24h":
        return _result("ABSTAIN", "candle-resolution", "Candle intervals cannot establish prices at the two exact instants.", quote_text, refs)
    return _assess_closed_candles(hist, observed, created, claimed, refs, quote_text)


def _assess_closed_candles(hist, observed, created, claimed, refs, quote_text):
    width = hist.get("minute_size")
    if type(width) is not int or width not in (1, 5) or not isinstance(hist.get("candles"), list):
        return _result("ABSTAIN", "candles-needed", "The original 1- or 5-minute trade candles are required.", quote_text, refs)
    seconds = 60 * width
    through = int(observed.timestamp()) // seconds * seconds
    end = through - seconds
    start = end - 86400
    times = {}
    for row in hist["candles"]:
        if not isinstance(row, (tuple, list)) or len(row) != 6 or type(row[0]) is not int or row[0] not in (start, end):
            continue
        close, volume = _decimal(row[4]), _decimal(row[5])
        if row[0] in times or close is None or close <= 0 or volume is None or volume <= 0:
            return _result("ABSTAIN", "invalid-candle", "A required trade candle is ambiguous or unusable.", quote_text, refs)
        times[row[0]] = close
    if (len(times) != 2 or created.timestamp() >= start + seconds
            or _timestamp(hist["observed_at"]).timestamp() < through):
        return _result("ABSTAIN", "missing-candle", "Both completed trade candles at the selected UTC intervals are required.", quote_text, refs)
    with localcontext() as ctx:
        ctx.prec = 300
        pct = ((times[end] / times[start] - 1) * 100).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    times_desc = " and ".join(_utc(datetime.fromtimestamp(t + seconds, timezone.utc)) for t in (start, end))
    statement = f"The base token's USD close changed {pct:+,f}% between {width}-minute candles ending {times_desc} in this pool."
    refs.append(f"USD candle closes: {times[start]:f} to {times[end]:f}.")
    if claimed is not None and claimed != pct:
        return _result("BLOCK", "candle-mismatch", "The proposed percentage differs from the close-to-close return rounded to three decimals.", statement, refs)
    return _result("ALLOW", "candle-comparison", "Both completed USD trade candles are present, 24 hours apart.", statement, refs)
