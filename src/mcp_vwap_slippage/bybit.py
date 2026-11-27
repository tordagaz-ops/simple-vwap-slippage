"""Bybit spot market data: order books, VWAP, slippage and trading rules.

Only public ``/v5/market`` endpoints are used, so no API key is involved and
no account is touched.

Measured quirks of the public API that shape this module
--------------------------------------------------------
* ``limit`` defaults to **1** when it is omitted, so it is always sent
  explicitly. Forgetting it silently turns a depth query into a top-of-book
  query, which would make every VWAP identical to the best price.
* Every error arrives as ``HTTP 200`` with a non-zero ``retCode`` (usually
  ``10001``) and a human-readable ``retMsg``; the HTTP status alone is never
  enough to tell success from failure.
* Symbols are case-sensitive upstream -- ``btcusdt`` answers "Not supported
  symbols" -- so symbols are upper-cased before they leave this process.
* ``/v5/market/orderbook`` returns bids in descending and asks in ascending
  price order and omits zero-size levels, but both are re-normalised here so
  the arithmetic below never depends on upstream ordering.

The module is pure except for :class:`BybitClient`: the parsing, the VWAP
walk and the rule checking are plain functions that take plain data and can be
tested without a network or an event loop.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Iterable, Mapping, Sequence

from .core import HttpClient, TTLCache, UpstreamError

__all__ = [
    "ALLOWED_LIMITS",
    "BASE_URL",
    "BOOK_TTL",
    "CATEGORY",
    "DEFAULT_LIMIT",
    "INSTRUMENTS_TTL",
    "MAX_LIMIT",
    "TICKERS_TTL",
    "Book",
    "BybitClient",
    "BybitError",
    "Fill",
    "Instrument",
    "Issue",
    "Level",
    "Tick",
    "check_constraints",
    "compute_fill",
    "depth_summary",
    "normalise_symbol",
    "parse_book",
    "parse_instruments",
    "parse_levels",
    "parse_tickers",
    "round_to_tick",
    "snap_limit",
    "slippage_curve",
]

BASE_URL = "https://api.bybit.com"
BOOK_PATH = "/v5/market/orderbook"
INSTRUMENTS_PATH = "/v5/market/instruments-info"
TICKERS_PATH = "/v5/market/tickers"

CATEGORY = "spot"

#: Bybit only honours these widths; anything else is snapped up to the next one.
ALLOWED_LIMITS: tuple[int, ...] = (1, 5, 25, 50, 100, 200, 500, 1000)
DEFAULT_LIMIT = 25
MAX_LIMIT = ALLOWED_LIMITS[-1]

#: Market data goes stale in seconds; instrument rules change a few times a year.
BOOK_TTL = 1.5
INSTRUMENTS_TTL = 3600.0
#: 24-hour turnover barely moves minute to minute but orders a search list well.
TICKERS_TTL = 60.0

#: A guard so a paginated instruments crawl can never run away.
MAX_INSTRUMENT_PAGES = 5

SIDES = ("buy", "sell")
AMOUNT_UNITS = ("quote", "base")


class BybitError(Exception):
    """A refusal from Bybit, already classified into a stable ``code``."""

    def __init__(self, code: str, detail: str = "", **context: Any) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.context = context

    def as_dict(self) -> dict[str, Any]:
        return {"error": self.code, "detail": self.detail, **self.context}


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def normalise_symbol(raw: Any) -> str | None:
    """Upper-case and trim a symbol, or return ``None`` when it is not usable.

    Bybit treats symbols as case-sensitive, so ``btcusdt`` is rejected upstream
    while ``BTCUSDT`` works. Normalising here turns a confusing remote error
    into the answer the caller obviously meant.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip().upper()
    if not text:
        return None
    if len(text) > 32:
        return None
    if not all(ch.isascii() and (ch.isalnum() or ch in "-_./") for ch in text):
        return None
    return text


def snap_limit(want: int) -> int:
    """Round a requested depth up to the nearest width Bybit actually serves."""
    try:
        width = int(want)
    except (TypeError, ValueError):
        width = DEFAULT_LIMIT
    width = max(1, min(MAX_LIMIT, width))
    for allowed in ALLOWED_LIMITS:
        if allowed >= width:
            return allowed
    return MAX_LIMIT


def _as_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return out


def _classify(ret_code: int, message: str) -> str:
    """Map Bybit's free-text ``retMsg`` onto one of our stable error codes.

    The order matters: "Not supported symbols" is the answer for both an
    unknown ticker and a mis-cased one, and it must be checked before the
    generic fallbacks.
    """
    text = message.lower()
    if "not supported" in text or "not found" in text or "does not exist" in text:
        return "unknown_symbol"
    if "missing" in text or "required" in text:
        return "missing_param"
    if "limit" in text:
        return "invalid_limit"
    return "upstream_rejected"


def _envelope(payload: Any) -> Any:
    """Unwrap ``{"retCode": 0, "result": ...}`` or raise :class:`BybitError`."""
    if not isinstance(payload, dict):
        raise BybitError("bad_payload", "upstream payload is not a JSON object")
    raw_code = payload.get("retCode")
    if raw_code is None:
        raise BybitError("bad_payload", "upstream payload has no retCode")
    try:
        code = int(raw_code)
    except (TypeError, ValueError):
        raise BybitError("bad_payload", f"retCode {raw_code!r} is not a number") from None
    if code != 0:
        message = str(payload.get("retMsg") or f"retCode {code}")
        raise BybitError(_classify(code, message), message, ret_code=code)
    return payload.get("result")


@dataclass(frozen=True, slots=True)
class Level:
    """One price level of the ladder, always in base units."""

    price: float
    size: float

    @property
    def notional(self) -> float:
        """Quote-currency value of the resting size at this level."""
        return self.price * self.size

    def as_dict(self) -> dict[str, float]:
        return {"price": self.price, "size": self.size, "notional": self.notional}


def parse_levels(raw: Any, *, descending: bool) -> tuple[Level, ...]:
    """Parse ``[["price", "size"], ...]`` into ordered, positive levels.

    Junk rows (wrong arity, unparsable numbers, non-positive price or size,
    infinities) are dropped rather than raising: a market-data feed that emits
    one bad row should not cost the caller the whole book.
    """
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    out: list[Level] = []
    for item in raw:
        if not isinstance(item, Sequence) or isinstance(item, (str, bytes)) or len(item) < 2:
            continue
        price = _as_float(item[0])
        size = _as_float(item[1])
        if price is None or size is None or price <= 0.0 or size <= 0.0:
            continue
        out.append(Level(price=price, size=size))
    out.sort(key=lambda level: level.price, reverse=descending)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class Book:
    """A point-in-time order book for one spot pair."""

    symbol: str
    bids: tuple[Level, ...] = ()
    asks: tuple[Level, ...] = ()
    timestamp: int | None = None
    update_id: int | None = None
    sequence: int | None = None

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> float | None:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2.0

    @property
    def spread(self) -> float | None:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        return ask - bid

    @property
    def spread_bps(self) -> float | None:
        """Spread as basis points of the mid price, the usual cost floor."""
        mid, spread = self.mid, self.spread
        if mid is None or spread is None or mid <= 0.0:
            return None
        return spread / mid * 10_000.0

    @property
    def empty(self) -> bool:
        return not self.bids and not self.asks


def parse_book(payload: Any, symbol: str | None = None) -> Book:
    """Turn a ``/v5/market/orderbook`` body into a :class:`Book`."""
    result = _envelope(payload)
    if not isinstance(result, Mapping):
        raise BybitError("bad_payload", "orderbook result is not a JSON object")
    resolved = normalise_symbol(result.get("s")) or normalise_symbol(symbol) or ""
    return Book(
        symbol=resolved,
        bids=parse_levels(result.get("b"), descending=True),
        asks=parse_levels(result.get("a"), descending=False),
        timestamp=_as_int(result.get("ts")),
        update_id=_as_int(result.get("u")),
        sequence=_as_int(result.get("seq")),
    )


@dataclass(frozen=True, slots=True)
class Instrument:
    """Trading rules for one spot pair, kept as literal strings.

    The numbers stay strings on purpose: ``basePrecision`` is ``"0.000001"``
    and ``tickSize`` is ``"0.01"``, and a float round-trip would lose exactly
    the trailing zeros that tell a caller how many decimals it may send.
    """

    symbol: str
    base_coin: str
    quote_coin: str
    status: str
    base_precision: str
    quote_precision: str
    tick_size: str
    min_order_qty: str
    max_order_qty: str
    min_order_amt: str
    max_order_amt: str
    max_market_order_qty: str | None = None
    max_limit_order_qty: str | None = None

    @property
    def trading(self) -> bool:
        """Whether the pair accepts orders right now."""
        return self.status.lower() == "trading"

    @property
    def min_qty(self) -> float | None:
        return _as_float(self.min_order_qty)

    @property
    def max_qty(self) -> float | None:
        return _as_float(self.max_order_qty)

    @property
    def min_notional(self) -> float | None:
        return _as_float(self.min_order_amt)

    @property
    def max_notional(self) -> float | None:
        return _as_float(self.max_order_amt)

    @property
    def tick(self) -> float | None:
        return _as_float(self.tick_size)

    @property
    def qty_decimals(self) -> int | None:
        return _decimals(self.base_precision)

    @property
    def price_decimals(self) -> int | None:
        return _decimals(self.tick_size)

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "base_coin": self.base_coin,
            "quote_coin": self.quote_coin,
            "status": self.status,
        }

    def rules(self) -> dict[str, Any]:
        return {
            "min_order_qty": self.min_qty,
            "max_order_qty": self.max_qty,
            "min_order_amt": self.min_notional,
            "max_order_amt": self.max_notional,
            "tick_size": self.tick_size,
            "quantity_step": self.base_precision,
            "price_decimals": self.price_decimals,
            "quantity_decimals": self.qty_decimals,
        }


def _decimals(text: Any) -> int | None:
    """Count the decimal places in a precision string such as ``"0.000001"``."""
    if text in (None, ""):
        return None
    raw = str(text).strip().lower()
    if not raw or "e" in raw or raw in {"nan", "inf", "-inf"}:
        return None
    if "." not in raw:
        return 0
    fraction = raw.split(".", 1)[1].rstrip("0")
    return len(fraction)


def _instrument_from(row: Mapping[str, Any]) -> Instrument | None:
    symbol = normalise_symbol(row.get("symbol"))
    if not symbol:
        return None
    lot = row.get("lotSizeFilter")
    price = row.get("priceFilter")
    lot = lot if isinstance(lot, Mapping) else {}
    price = price if isinstance(price, Mapping) else {}

    def text(source: Mapping[str, Any], key: str, default: str = "") -> str:
        value = source.get(key)
        return default if value in (None, "") else str(value)

    return Instrument(
        symbol=symbol,
        base_coin=str(row.get("baseCoin") or "").upper(),
        quote_coin=str(row.get("quoteCoin") or "").upper(),
        status=str(row.get("status") or ""),
        base_precision=text(lot, "basePrecision"),
        quote_precision=text(lot, "quotePrecision"),
        tick_size=text(price, "tickSize"),
        min_order_qty=text(lot, "minOrderQty"),
        max_order_qty=text(lot, "maxOrderQty"),
        min_order_amt=text(lot, "minOrderAmt"),
        max_order_amt=text(lot, "maxOrderAmt"),
        max_market_order_qty=text(lot, "maxMarketOrderQty") or None,
        max_limit_order_qty=text(lot, "maxLimitOrderQty") or None,
    )


def parse_instruments(payload: Any) -> dict[str, Instrument]:
    """Turn one ``/v5/market/instruments-info`` page into ``{symbol: rules}``."""
    result = _envelope(payload)
    rows = result.get("list") if isinstance(result, Mapping) else None
    if not isinstance(rows, list):
        raise BybitError("bad_payload", "instruments result has no list")
    out: dict[str, Instrument] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        instrument = _instrument_from(row)
        if instrument is not None:
            out[instrument.symbol] = instrument
    if not out:
        raise BybitError("bad_payload", "instruments list is empty")
    return out


@dataclass(frozen=True, slots=True)
class Tick:
    """The 24-hour rolling summary for one pair, used to rank search results."""

    symbol: str
    last_price: float | None
    turnover_24h: float | None
    volume_24h: float | None
    change_24h: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "last_price": self.last_price,
            "change_24h": self.change_24h,
            "volume_24h": self.volume_24h,
            "turnover_24h": self.turnover_24h,
        }


def parse_tickers(payload: Any) -> dict[str, Tick]:
    """Turn a ``/v5/market/tickers`` body into ``{symbol: Tick}``."""
    result = _envelope(payload)
    rows = result.get("list") if isinstance(result, Mapping) else None
    if not isinstance(rows, list):
        raise BybitError("bad_payload", "tickers result has no list")
    out: dict[str, Tick] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        symbol = normalise_symbol(row.get("symbol"))
        if not symbol:
            continue
        out[symbol] = Tick(
            symbol=symbol,
            last_price=_as_float(row.get("lastPrice")),
            turnover_24h=_as_float(row.get("turnover24h")),
            volume_24h=_as_float(row.get("volume24h")),
            change_24h=_as_float(row.get("price24hPcnt")),
        )
    if not out:
        raise BybitError("bad_payload", "tickers list is empty")
    return out


# --------------------------------------------------------------------------- #
# VWAP and slippage
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Fill:
    """The hypothetical execution of one market order against a book."""

    side: str
    amount: float
    unit: str
    base_qty: float
    quote_qty: float
    filled: float
    complete: bool
    levels_consumed: int
    worst_price: float | None = None
    reference_price: float | None = None
    reason: str | None = None

    @property
    def vwap(self) -> float | None:
        """Quote paid (or received) per base unit."""
        if self.base_qty <= 0.0:
            return None
        return self.quote_qty / self.base_qty

    @property
    def slippage(self) -> float | None:
        """Signed fraction versus the touch: positive is always worse.

        A buy is measured against the best ask (paying more is worse) and a
        sell against the best bid (receiving less is worse), so the same
        positive number means "cost" on both sides.
        """
        vwap, reference = self.vwap, self.reference_price
        if vwap is None or reference is None or reference <= 0.0:
            return None
        if self.side == "buy":
            value = (vwap - reference) / reference
        else:
            value = (reference - vwap) / reference
        # ``vwap`` is quote_qty / base_qty, so filling inside one level can land
        # at -1.2e-16. That is division noise, not a fill better than the touch,
        # and it used to break any "slippage never decreases" comparison.
        return 0.0 if -1e-9 < value < 0.0 else value

    @property
    def slippage_bps(self) -> float | None:
        """Slippage in basis points, the unit traders actually quote."""
        value = self.slippage
        return None if value is None else value * 10_000.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "amount": self.amount,
            "amount_unit": self.unit,
            "filled": self.filled,
            "complete": self.complete,
            "base_qty": self.base_qty,
            "quote_qty": self.quote_qty,
            "vwap": self.vwap,
            "slippage": self.slippage,
            "slippage_bps": self.slippage_bps,
            "levels_consumed": self.levels_consumed,
            "worst_price": self.worst_price,
            "reason": self.reason,
        }


def compute_fill(
    book: Book,
    side: str,
    amount: float,
    unit: str = "quote",
) -> Fill:
    """Walk the book and price a market order of ``amount``.

    ``unit`` says what ``amount`` counts: ``"quote"`` means "spend (buy) or
    receive (sell) this much USDT", ``"base"`` means "buy or sell this many
    BTC". Both directions are supported because "buy $1000 of BTC" and "buy
    0.01 BTC" are different questions with different answers.

    The walk stops when the requested size is met or the book runs out; an
    exhausted book yields ``complete=False`` with the VWAP of whatever *was*
    fillable, which is more useful than an error.
    """
    if side not in SIDES:
        raise ValueError(f"side must be one of {SIDES}, got {side!r}")
    if unit not in AMOUNT_UNITS:
        raise ValueError(f"unit must be one of {AMOUNT_UNITS}, got {unit!r}")
    if not math.isfinite(amount) or amount <= 0.0:
        raise ValueError("amount must be a positive finite number")

    levels = book.asks if side == "buy" else book.bids
    reference = book.best_ask if side == "buy" else book.best_bid
    if not levels:
        return Fill(
            side=side,
            amount=amount,
            unit=unit,
            base_qty=0.0,
            quote_qty=0.0,
            filled=0.0,
            complete=False,
            levels_consumed=0,
            reference_price=reference,
            reason="empty_book",
        )

    # A relative tolerance keeps float noise from reporting a 1e-16 shortfall
    # as an incomplete fill.
    tolerance = amount * 1e-9
    remaining = amount
    base_total = 0.0
    quote_total = 0.0
    worst: float | None = None
    consumed = 0

    for level in levels:
        if remaining <= tolerance:
            break
        if unit == "quote":
            chunk_quote = min(remaining, level.notional)
            chunk_base = chunk_quote / level.price
        else:
            chunk_base = min(remaining, level.size)
            chunk_quote = chunk_base * level.price
        if chunk_base <= 0.0 or chunk_quote <= 0.0:
            continue
        base_total += chunk_base
        quote_total += chunk_quote
        remaining -= chunk_quote if unit == "quote" else chunk_base
        worst = level.price
        consumed += 1

    complete = remaining <= tolerance
    filled = amount - max(remaining, 0.0)
    # The side the caller asked for is known exactly, so take it from ``filled``
    # rather than from the running sum: adding a few hundred level chunks
    # otherwise leaves a 1e-10 residue that surfaces as
    # "spent 1000000.0000000001". Only the derived side keeps its own sum.
    if unit == "quote":
        quote_total = filled
    else:
        base_total = filled
    return Fill(
        side=side,
        amount=amount,
        unit=unit,
        base_qty=base_total,
        quote_qty=quote_total,
        filled=filled,
        complete=complete,
        levels_consumed=consumed,
        worst_price=worst,
        reference_price=reference,
        reason=None if complete else "insufficient_depth",
    )


def slippage_curve(
    book: Book,
    side: str,
    amounts: Iterable[float],
    unit: str = "quote",
) -> tuple[Fill, ...]:
    """Price several order sizes against one snapshot of the same book.

    Doing them together matters: separate calls would each fetch their own
    book and the points would not be comparable.
    """
    return tuple(compute_fill(book, side, amount, unit) for amount in amounts)


def depth_summary(book: Book, levels: int | None = None) -> dict[str, Any]:
    """Total resting size per side, in base and in quote terms."""
    bids = book.bids if levels is None else book.bids[:levels]
    asks = book.asks if levels is None else book.asks[:levels]
    bid_base = sum(level.size for level in bids)
    bid_quote = sum(level.notional for level in bids)
    ask_base = sum(level.size for level in asks)
    ask_quote = sum(level.notional for level in asks)
    total = bid_quote + ask_quote
    return {
        "bids": {"levels": len(bids), "base": bid_base, "quote": bid_quote},
        "asks": {"levels": len(asks), "base": ask_base, "quote": ask_quote},
        # Share of resting quote value sitting on the bid: >0.5 means the book
        # leans towards buyers, which usually means less slippage for sellers.
        "imbalance": (bid_quote / total) if total > 0.0 else None,
    }


# --------------------------------------------------------------------------- #
# Trading-rule validation
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Issue:
    """One broken exchange rule, with the numbers needed to explain it."""

    code: str
    params: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, **self.params}


def check_constraints(
    instrument: Instrument,
    *,
    quantity: float | None = None,
    price: float | None = None,
    notional: float | None = None,
    market: bool = False,
) -> tuple[Issue, ...]:
    """Check an order against the pair's published limits.

    ``notional`` is checked only when the caller knows it: for a market order
    the average price is not known until the book is walked, so the server
    passes the VWAP-derived value.
    """
    issues: list[Issue] = []

    if not instrument.trading:
        issues.append(Issue("not_trading", {"status": instrument.status}))

    if quantity is not None:
        minimum = instrument.min_qty
        if minimum is not None and quantity < minimum:
            issues.append(
                Issue("min_quantity", {"value": quantity, "minimum": minimum})
            )
        ceiling = instrument.max_qty
        if market and instrument.max_market_order_qty:
            market_ceiling = _as_float(instrument.max_market_order_qty)
            if market_ceiling is not None:
                ceiling = market_ceiling
        if ceiling is not None and quantity > ceiling:
            issues.append(Issue("max_quantity", {"value": quantity, "maximum": ceiling}))
        decimals = instrument.qty_decimals
        if decimals is not None and _over_precise(quantity, decimals):
            issues.append(
                Issue("quantity_precision", {"value": quantity, "decimals": decimals})
            )

    if price is not None:
        tick = instrument.tick
        if tick is not None and tick > 0.0 and not _is_multiple(price, tick):
            issues.append(Issue("tick_size", {"value": price, "tick": tick}))

    if notional is not None:
        minimum_amt = instrument.min_notional
        if minimum_amt is not None and notional < minimum_amt:
            issues.append(
                Issue("min_notional", {"value": notional, "minimum": minimum_amt})
            )
        maximum_amt = instrument.max_notional
        if maximum_amt is not None and notional > maximum_amt:
            issues.append(
                Issue("max_notional", {"value": notional, "maximum": maximum_amt})
            )

    return tuple(issues)


def _over_precise(value: float, decimals: int) -> bool:
    """Whether ``value`` carries more decimals than ``decimals`` allows."""
    scaled = value * (10 ** decimals)
    return abs(scaled - round(scaled)) > 1e-9 * max(1.0, abs(scaled))


def _is_multiple(value: float, step: float) -> bool:
    """Whether ``value`` sits on a multiple of ``step`` within float tolerance."""
    if step <= 0.0:
        return True
    ratio = value / step
    return abs(ratio - round(ratio)) < 1e-6


def round_to_tick(value: float, tick: float, *, upward: bool) -> float:
    """Round ``value`` to a valid tick, away from the caller in ``upward``.

    A buy limit is rounded up and a sell limit down, so the suggested price
    stays executable instead of landing just inside the touch.
    """
    if tick <= 0.0 or not math.isfinite(value):
        return value

    mode = ROUND_CEILING if upward else ROUND_FLOOR
    try:
        dec_value = Decimal(str(value))
        dec_tick = Decimal(str(tick))
    except (ArithmeticError, ValueError):  # pragma: no cover - defensive
        return value
    steps = (dec_value / dec_tick).to_integral_value(rounding=mode)
    return float((steps * dec_tick).normalize())


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


class BybitClient:
    """Cached read-only access to Bybit's public spot market endpoints.

    Books live for :data:`BOOK_TTL` seconds so a burst of identical quotes
    costs one upstream call, while instruments live for an hour because the
    rules change only when Bybit lists or re-parameterises a pair.
    """

    def __init__(
        self,
        http: HttpClient | None = None,
        *,
        book_ttl: float = BOOK_TTL,
        instruments_ttl: float = INSTRUMENTS_TTL,
        tickers_ttl: float = TICKERS_TTL,
    ) -> None:
        self._http = http or HttpClient(BASE_URL, attempts=3)
        self._books = TTLCache(max_entries=64)
        self._instruments = TTLCache(max_entries=2)
        self._tickers = TTLCache(max_entries=2)
        self._book_ttl = book_ttl
        self._instruments_ttl = instruments_ttl
        self._tickers_ttl = tickers_ttl

    async def aclose(self) -> None:
        await self._http.aclose()

    async def book(self, symbol: str, limit: int = DEFAULT_LIMIT) -> Book:
        """Fetch (or reuse) the order book for ``symbol`` at width ``limit``."""
        normalised = normalise_symbol(symbol)
        if not normalised:
            raise BybitError("invalid_symbol", f"{symbol!r} is not a usable symbol")
        width = snap_limit(limit)
        key = f"{normalised}:{width}"

        async def fetch() -> Book:
            payload = await self._http.get_json(
                BOOK_PATH,
                {"category": CATEGORY, "symbol": normalised, "limit": width},
            )
            return parse_book(payload, symbol=normalised)

        return await self._books.get_or_set(key, self._book_ttl, fetch)

    async def instruments(self) -> dict[str, Instrument]:
        """Fetch (or reuse) the full spot instrument list."""
        return await self._instruments.get_or_set(
            "instruments", self._instruments_ttl, self._load_instruments
        )

    async def _load_instruments(self) -> dict[str, Instrument]:
        merged: dict[str, Instrument] = {}
        cursor: str | None = None
        for _ in range(MAX_INSTRUMENT_PAGES):
            params: dict[str, Any] = {"category": CATEGORY}
            if cursor:
                params["cursor"] = cursor
            payload = await self._http.get_json(INSTRUMENTS_PATH, params)
            page = parse_instruments(payload)
            merged.update(page)
            result = payload.get("result") if isinstance(payload, Mapping) else None
            next_cursor = None
            if isinstance(result, Mapping):
                next_cursor = result.get("nextPageCursor") or None
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        if not merged:  # pragma: no cover - parse_instruments already guards this
            raise BybitError("bad_payload", "instrument list came back empty")
        return merged

    async def instrument(self, symbol: str) -> Instrument | None:
        """Return the rules for one pair, or ``None`` if Bybit does not list it."""
        normalised = normalise_symbol(symbol)
        if not normalised:
            return None
        return (await self.instruments()).get(normalised)

    async def instrument_safe(self, symbol: str) -> Instrument | None:
        """Best-effort :meth:`instrument`: enrichment must never sink a quote."""
        try:
            return await self.instrument(symbol)
        except (BybitError, UpstreamError):
            return None

    async def tickers(self) -> dict[str, Tick]:
        """Fetch (or reuse) the 24-hour summary for every listed spot pair.

        One request covers the whole market, which is why search results can be
        ordered by turnover without a request per pair.
        """

        async def fetch() -> dict[str, Tick]:
            payload = await self._http.get_json(
                TICKERS_PATH, {"category": CATEGORY}
            )
            return parse_tickers(payload)

        return await self._tickers.get_or_set("tickers", self._tickers_ttl, fetch)

    async def tickers_safe(self) -> dict[str, Tick]:
        """Best-effort :meth:`tickers`; ranking is a nicety, not a requirement."""
        try:
            return await self.tickers()
        except (BybitError, UpstreamError):
            return {}
