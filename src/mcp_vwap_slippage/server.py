"""MCP server: Bybit spot order books priced as VWAP, with slippage.

Five read-only tools:

``get_order_book``           the ladder, the spread and the resting depth
``quote_market_order``       VWAP and slippage for one market order
``get_slippage_curve``       the same order at several sizes, one snapshot
``check_order_constraints``  the pair's published trading rules, applied
``search_symbols``           find a listed pair and its rules

No API key is needed, no account is read and no order is ever placed.

Two implementation rules matter here:

* This module must **not** use ``from __future__ import annotations``. Tool
  functions are closures over ``loc`` and ``data``; with postponed
  annotations FastMCP would try to resolve them as strings at registration
  time and fail.
* Every tool answers with a dict. Validation problems and upstream refusals
  come back as ``{"error": code, "message": ...}`` rather than as exceptions,
  so a model always gets something it can read.
"""

import math
import os
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .bybit import (
    AMOUNT_UNITS,
    MAX_LIMIT,
    SIDES,
    Book,
    BybitClient,
    BybitError,
    Fill,
    Instrument,
    check_constraints,
    compute_fill,
    depth_summary,
    normalise_symbol,
    round_to_tick,
)
from .core import UpstreamError, err, fmt_pct, ms_to_iso, round_or_none
from .i18n import Locale

__all__ = ["SERVER_NAME", "build_server", "main"]

SERVER_NAME = "simple-vwap-slippage"
SOURCE_NAME = "Bybit"
SOURCE_URL = "https://www.bybit.com/en/trade/spot/BTC/USDT"

DEFAULT_DEPTH = 20
MIN_DEPTH = 1
MAX_DEPTH = MAX_LIMIT
DEFAULT_MAX_LEVELS = 200
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 100
MAX_CURVE_POINTS = 12

#: Prices and sizes span seven orders of magnitude on Bybit (0.00000123 SHIB
#: to 120000 BTC), so precision is fixed in decimals rather than significant
#: digits: ten places is enough for both ends of that range.
PRICE_DIGITS = 10
SIZE_DIGITS = 10
RATIO_DIGITS = 8
BPS_DIGITS = 4
PERCENT_DIGITS = 6


# --------------------------------------------------------------------------- #
# Small formatting helpers
# --------------------------------------------------------------------------- #


def _price(value: float | None) -> float | None:
    return round_or_none(value, PRICE_DIGITS)


def _size(value: float | None) -> float | None:
    return round_or_none(value, SIZE_DIGITS)


def _ratio(value: float | None) -> float | None:
    return round_or_none(value, RATIO_DIGITS)


def _bps(value: float | None) -> float | None:
    return round_or_none(value, BPS_DIGITS)


def _fmt_number(value: Any) -> str:
    """Write a number the way a trader does: no exponent, no float noise.

    ``str(0.000001)`` is ``'1e-06'``, which reads badly inside a sentence about
    a minimum order size, so message interpolation goes through here.
    """
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if not isinstance(value, float):
        return str(value)
    if value == 0.0:
        return "0"
    text = f"{value:.10f}".rstrip("0").rstrip(".")
    return text or "0"


def _level_payload(level: Any) -> dict[str, Any]:
    return {
        "price": _price(level.price),
        "size": _size(level.size),
        "notional": _size(level.notional),
    }


def _depth_payload(summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "bids": {
            "levels": summary["bids"]["levels"],
            "base": _size(summary["bids"]["base"]),
            "quote": _size(summary["bids"]["quote"]),
        },
        "asks": {
            "levels": summary["asks"]["levels"],
            "base": _size(summary["asks"]["base"]),
            "quote": _size(summary["asks"]["quote"]),
        },
        "imbalance": _ratio(summary["imbalance"]),
    }


def _book_context(book: Book) -> dict[str, Any]:
    """The snapshot a quote was priced against, so it can be sanity-checked."""
    return {
        "timestamp": ms_to_iso(book.timestamp),
        "best_bid": _price(book.best_bid),
        "best_ask": _price(book.best_ask),
        "mid": _price(book.mid),
        "spread_bps": _bps(book.spread_bps),
        "levels": {"bids": len(book.bids), "asks": len(book.asks)},
    }


def _pair_payload(instrument: Instrument | None) -> dict[str, Any]:
    if instrument is None:
        return {"base_coin": None, "quote_coin": None}
    return {
        "base_coin": instrument.base_coin,
        "quote_coin": instrument.quote_coin,
        "tick_size": instrument.tick_size,
    }


# --------------------------------------------------------------------------- #
# Argument validation
# --------------------------------------------------------------------------- #


class _BadInput(Exception):
    """A caller mistake that becomes an ``{"error": ...}`` payload."""

    def __init__(
        self,
        code: str,
        params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.params = params or {}
        self.context = context or {}

    def payload(self, locale: Locale) -> dict[str, Any]:
        # The parameters that broke are echoed back untouched, so a model can
        # correct the call without re-deriving them from the sentence.
        extra = {**self.params, **self.context}
        return err(self.code, locale.t(f"err.{self.code}", **self.params), **extra)


def _positive(raw: Any) -> float | None:
    """A finite, strictly positive float, or ``None``. Booleans are not numbers."""
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0.0:
        return None
    return value


def _symbol_arg(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _BadInput("empty_symbol")
    symbol = normalise_symbol(raw)
    if not symbol:
        raise _BadInput("invalid_symbol", {"symbol": str(raw)})
    return symbol


def _side_arg(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text not in SIDES:
        raise _BadInput("invalid_side", {"side": str(raw)})
    return text


def _amount_arg(raw: Any) -> float:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _BadInput("empty_amount")
    value = _positive(raw)
    if value is None:
        raise _BadInput("invalid_amount", {"value": str(raw)})
    return value


def _amounts_arg(raw: Any) -> list[float]:
    if raw is None or isinstance(raw, (str, bytes)):
        raise _BadInput("empty_amounts")
    try:
        items = list(raw)
    except TypeError:
        raise _BadInput("empty_amounts") from None
    values: list[float] = []
    for item in items:
        value = _positive(item)
        if value is None:
            raise _BadInput("invalid_amount", {"value": str(item)})
        values.append(value)
    if not values:
        raise _BadInput("empty_amounts")
    if len(values) > MAX_CURVE_POINTS:
        raise _BadInput(
            "too_many_amounts", {"count": len(values), "limit": MAX_CURVE_POINTS}
        )
    return values


def _unit_arg(raw: Any, side: str) -> str:
    """Resolve the amount unit, defaulting to how each side is usually spoken.

    "Buy 1000 USDT of BTC" and "sell 0.5 BTC" are the natural phrasings, so a
    buy defaults to a quote-sized order and a sell to a base-sized one.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "quote" if side == "buy" else "base"
    text = str(raw).strip().lower()
    if text not in AMOUNT_UNITS:
        raise _BadInput("invalid_amount_unit", {"value": str(raw)})
    return text


def _count_arg(raw: Any, code: str, low: int, high: int) -> int:
    if isinstance(raw, bool) or raw is None:
        raise _BadInput(code, {"value": str(raw), "limit": high})
    if isinstance(raw, float) and not raw.is_integer():
        raise _BadInput(code, {"value": str(raw), "limit": high})
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _BadInput(code, {"value": str(raw), "limit": high}) from None
    if not low <= value <= high:
        raise _BadInput(code, {"value": str(raw), "limit": high})
    return value


def _quantity_arg(raw: Any) -> float:
    if raw is None:
        raise _BadInput("empty_quantity")
    value = _positive(raw)
    if value is None:
        raise _BadInput("invalid_quantity", {"value": str(raw)})
    return value


def _optional_price(raw: Any) -> float | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    value = _positive(raw)
    if value is None:
        raise _BadInput("invalid_price", {"value": str(raw)})
    return value


# --------------------------------------------------------------------------- #
# Failure translation
# --------------------------------------------------------------------------- #


def _failure(exc: Exception, locale: Locale, **extra: Any) -> dict[str, Any]:
    """Turn a classified upstream error into a payload in the active language."""
    code = getattr(exc, "code", "upstream_rejected")
    symbol = str(extra.get("symbol") or "")
    key = f"err.{code}"
    text = locale.t(key, symbol=symbol, value=symbol)
    if text == key:
        # No message specific to this code: use the generic one for its class.
        fallback = (
            "err.upstream_rejected" if isinstance(exc, BybitError) else "err.upstream_unavailable"
        )
        text = locale.t(fallback)
    return err(code, text, **extra)


# --------------------------------------------------------------------------- #
# Server
# --------------------------------------------------------------------------- #


def build_server(
    locale: Locale | None = None,
    client: BybitClient | None = None,
) -> FastMCP:
    """Build the FastMCP application with the given locale and upstream client."""
    loc = locale or Locale()
    data = client or BybitClient()

    server = FastMCP(
        SERVER_NAME,
        instructions=loc.t("server.instructions"),
        host=os.getenv("MCP_HOST", "0.0.0.0"),
        port=_port(),
    )

    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

    def described(key: str) -> Any:
        """A per-parameter description, resolved in the active language.

        Parameter docs matter more than they look: a model that does not know
        that ``amount`` means USDT for a buy will pass a coin quantity and get
        a misleading quote, so every argument says what it counts.
        """
        return Field(description=loc.t(key))

    # ------------------------------------------------------------------ #
    # 1. Order book
    # ------------------------------------------------------------------ #
    @server.tool(
        name="get_order_book",
        title=loc.t("tool.get_order_book.title"),
        description=loc.t("tool.get_order_book.description"),
        annotations=read_only,
    )
    async def get_order_book(
        symbol: Annotated[str, described("param.symbol")],
        depth: Annotated[int, described("param.depth")] = DEFAULT_DEPTH,
    ) -> dict[str, Any]:
        """Live Bybit spot order book with both ladders, the spread and depth."""
        try:
            pair = _symbol_arg(symbol)
            width = _count_arg(depth, "invalid_depth", MIN_DEPTH, MAX_DEPTH)
        except _BadInput as bad:
            return bad.payload(loc)

        try:
            book = await data.book(pair, width)
        except (BybitError, UpstreamError) as exc:
            return _failure(exc, loc, symbol=pair)

        if book.empty:
            return err("empty_book", loc.t("err.empty_book", symbol=pair), symbol=pair)

        instrument = await data.instrument_safe(pair)
        bids = book.bids[:width]
        asks = book.asks[:width]
        payload: dict[str, Any] = {
            "symbol": book.symbol or pair,
            **_pair_payload(instrument),
            "timestamp": ms_to_iso(book.timestamp),
            "update_id": book.update_id,
            "sequence": book.sequence,
            "best_bid": _price(book.best_bid),
            "best_ask": _price(book.best_ask),
            "mid": _price(book.mid),
            "spread": _price(book.spread),
            "spread_bps": _bps(book.spread_bps),
            "levels": {"requested": width, "bids": len(bids), "asks": len(asks)},
            "bids": [_level_payload(level) for level in bids],
            "asks": [_level_payload(level) for level in asks],
            "depth": _depth_payload(depth_summary(book, width)),
        }
        return payload

    # ------------------------------------------------------------------ #
    # 2. One market order
    # ------------------------------------------------------------------ #
    @server.tool(
        name="quote_market_order",
        title=loc.t("tool.quote_market_order.title"),
        description=loc.t("tool.quote_market_order.description"),
        annotations=read_only,
    )
    async def quote_market_order(
        symbol: Annotated[str, described("param.symbol")],
        side: Annotated[str, described("param.side")],
        amount: Annotated[float, described("param.amount")],
        amount_unit: Annotated[str | None, described("param.amount_unit")] = None,
        max_levels: Annotated[int, described("param.max_levels")] = DEFAULT_MAX_LEVELS,
    ) -> dict[str, Any]:
        """VWAP, slippage and fillability for one market order."""
        try:
            pair = _symbol_arg(symbol)
            trade_side = _side_arg(side)
            size = _amount_arg(amount)
            unit = _unit_arg(amount_unit, trade_side)
            width = _count_arg(max_levels, "invalid_max_levels", MIN_DEPTH, MAX_DEPTH)
        except _BadInput as bad:
            return bad.payload(loc)

        try:
            book = await data.book(pair, width)
        except (BybitError, UpstreamError) as exc:
            return _failure(exc, loc, symbol=pair)

        if book.empty:
            return err("empty_book", loc.t("err.empty_book", symbol=pair), symbol=pair)

        fill = compute_fill(book, trade_side, size, unit)
        instrument = await data.instrument_safe(pair)
        payload = _fill_payload(fill, book, instrument, pair)
        if not fill.complete:
            payload["message"] = loc.t(
                "msg.partial_fill",
                filled=_fmt_number(_size(fill.filled)),
                amount=_fmt_number(_size(fill.amount)),
            )
        return payload

    # ------------------------------------------------------------------ #
    # 3. Slippage curve
    # ------------------------------------------------------------------ #
    @server.tool(
        name="get_slippage_curve",
        title=loc.t("tool.get_slippage_curve.title"),
        description=loc.t("tool.get_slippage_curve.description"),
        annotations=read_only,
    )
    async def get_slippage_curve(
        symbol: Annotated[str, described("param.symbol")],
        side: Annotated[str, described("param.side")],
        amounts: Annotated[list[float], described("param.amounts")],
        amount_unit: Annotated[str | None, described("param.amount_unit")] = None,
        max_levels: Annotated[int, described("param.max_levels")] = DEFAULT_MAX_LEVELS,
    ) -> dict[str, Any]:
        """Slippage for several order sizes, all priced against one snapshot."""
        try:
            pair = _symbol_arg(symbol)
            trade_side = _side_arg(side)
            sizes = _amounts_arg(amounts)
            unit = _unit_arg(amount_unit, trade_side)
            width = _count_arg(max_levels, "invalid_max_levels", MIN_DEPTH, MAX_DEPTH)
        except _BadInput as bad:
            return bad.payload(loc)

        try:
            book = await data.book(pair, width)
        except (BybitError, UpstreamError) as exc:
            return _failure(exc, loc, symbol=pair)

        if book.empty:
            return err("empty_book", loc.t("err.empty_book", symbol=pair), symbol=pair)

        instrument = await data.instrument_safe(pair)
        points = [
            _curve_point(compute_fill(book, trade_side, size, unit)) for size in sizes
        ]
        return {
            "symbol": book.symbol or pair,
            **_pair_payload(instrument),
            "side": trade_side,
            "amount_unit": unit,
            "reference_price": _price(
                book.best_ask if trade_side == "buy" else book.best_bid
            ),
            "spread_bps": _bps(book.spread_bps),
            "book": _book_context(book),
            "points": points,
            "complete_points": sum(1 for point in points if point["complete"]),
            "message": None,
        }

    # ------------------------------------------------------------------ #
    # 4. Trading rules
    # ------------------------------------------------------------------ #
    @server.tool(
        name="check_order_constraints",
        title=loc.t("tool.check_order_constraints.title"),
        description=loc.t("tool.check_order_constraints.description"),
        annotations=read_only,
    )
    async def check_order_constraints(
        symbol: Annotated[str, described("param.symbol")],
        quantity: Annotated[float, described("param.quantity")],
        price: Annotated[float | None, described("param.price")] = None,
    ) -> dict[str, Any]:
        """Validate a proposed order against the pair's published rules."""
        try:
            pair = _symbol_arg(symbol)
            size = _quantity_arg(quantity)
            limit_price = _optional_price(price)
        except _BadInput as bad:
            return bad.payload(loc)

        # The strict lookup is used here on purpose: ``instrument_safe`` also
        # swallows transport failures, and "no such pair" must not be reported
        # when the real problem was that Bybit was unreachable.
        try:
            instrument = await data.instrument(pair)
        except (BybitError, UpstreamError) as exc:
            return _failure(exc, loc, symbol=pair)
        if instrument is None:
            return err(
                "unknown_symbol", loc.t("err.unknown_symbol", symbol=pair), symbol=pair
            )

        notional = size * limit_price if limit_price is not None else None
        issues = check_constraints(
            instrument, quantity=size, price=limit_price, notional=notional
        )
        rendered = [
            {
                "code": issue.code,
                **issue.params,
                "message": loc.t(
                    f"issue.{issue.code}",
                    **{name: _fmt_number(value) for name, value in issue.params.items()},
                ),
            }
            for issue in issues
        ]
        return {
            "symbol": instrument.symbol,
            "base_coin": instrument.base_coin,
            "quote_coin": instrument.quote_coin,
            "status": instrument.status,
            "trading": instrument.trading,
            "quantity": _size(size),
            "price": _price(limit_price),
            "notional": _size(notional),
            "valid": not issues,
            "issues": rendered,
            "rules": instrument.rules(),
            "message": None if issues else loc.t("msg.no_issues"),
        }

    # ------------------------------------------------------------------ #
    # 5. Symbol search
    # ------------------------------------------------------------------ #
    @server.tool(
        name="search_symbols",
        title=loc.t("tool.search_symbols.title"),
        description=loc.t("tool.search_symbols.description"),
        annotations=read_only,
    )
    async def search_symbols(
        query: Annotated[str, described("param.query")] = "",
        quote_coin: Annotated[str | None, described("param.quote_coin")] = None,
        limit: Annotated[int, described("param.limit")] = DEFAULT_SEARCH_LIMIT,
    ) -> dict[str, Any]:
        """Find listed spot pairs by symbol, base coin or quote coin."""
        try:
            count = _count_arg(limit, "invalid_max_results", 1, MAX_SEARCH_LIMIT)
        except _BadInput as bad:
            return bad.payload(loc)

        text = (query or "").strip()
        needle = text.upper()
        coin = (quote_coin or "").strip().upper() or None

        try:
            instruments = await data.instruments()
        except (BybitError, UpstreamError) as exc:
            return _failure(exc, loc)

        # One extra request covers every pair, so "most liquid first" is real
        # rather than alphabetical. It is optional: search still works without.
        tickers = await data.tickers_safe()

        scored: list[tuple[int, float, Instrument]] = []
        for instrument in instruments.values():
            score = _match_score(instrument, needle)
            if score is None:
                continue
            if coin is not None and instrument.quote_coin != coin:
                continue
            tick = tickers.get(instrument.symbol)
            turnover = tick.turnover_24h if tick and tick.turnover_24h else 0.0
            scored.append((score, -turnover, instrument))
        scored.sort(key=lambda row: (row[0], row[1]))

        symbols: list[dict[str, Any]] = []
        for _, _, instrument in scored[:count]:
            entry: dict[str, Any] = {
                "symbol": instrument.symbol,
                "base_coin": instrument.base_coin,
                "quote_coin": instrument.quote_coin,
                "status": instrument.status,
                "tick_size": instrument.tick_size,
                "min_order_qty": instrument.min_qty,
                "min_order_amt": instrument.min_notional,
            }
            tick = tickers.get(instrument.symbol)
            if tick is not None:
                entry["last_price"] = _price(tick.last_price)
                entry["change_24h"] = _ratio(tick.change_24h)
                entry["change_24h_percent"] = round_or_none(
                    fmt_pct(tick.change_24h, PERCENT_DIGITS), PERCENT_DIGITS
                )
                entry["turnover_24h"] = _size(tick.turnover_24h)
            symbols.append(entry)

        return {
            "query": text,
            "quote_coin": coin,
            "scanned": len(instruments),
            "matches": len(scored),
            "returned": len(symbols),
            "ranked_by": "24h turnover" if tickers else "symbol name",
            "symbols": symbols,
            "message": None
            if symbols
            else loc.t("msg.no_matches", query=text or quote_coin or ""),
        }

    return server


def _fill_payload(
    fill: Fill,
    book: Book,
    instrument: Instrument | None,
    symbol: str,
) -> dict[str, Any]:
    """Render one :class:`Fill` as a tool result."""
    payload: dict[str, Any] = {
        "symbol": book.symbol or symbol,
        **_pair_payload(instrument),
        "side": fill.side,
        "amount": _size(fill.amount),
        "amount_unit": fill.unit,
        "requested": _size(fill.amount),
        "filled": _size(fill.filled),
        "complete": fill.complete,
        "base_qty": _size(fill.base_qty),
        "quote_qty": _size(fill.quote_qty),
        "vwap": _price(fill.vwap),
        "reference_price": _price(fill.reference_price),
        "reference": "best_ask" if fill.side == "buy" else "best_bid",
        "slippage": _ratio(fill.slippage),
        "slippage_percent": round_or_none(
            fmt_pct(fill.slippage, PERCENT_DIGITS), PERCENT_DIGITS
        ),
        "slippage_bps": _bps(fill.slippage_bps),
        "levels_consumed": fill.levels_consumed,
        "worst_price": _price(fill.worst_price),
        "book": _book_context(book),
        "message": None,
    }
    # A limit price only makes sense for an order the book can actually fill:
    # a partial fill would need a deeper book, not a different price.
    if fill.complete and fill.worst_price is not None and instrument is not None:
        tick = instrument.tick
        if tick is not None and tick > 0.0 and instrument.trading:
            payload["suggested_limit_price"] = _price(
                round_to_tick(fill.worst_price, tick, upward=fill.side == "buy")
            )
    return payload


def _curve_point(fill: Fill) -> dict[str, Any]:
    """A compact row for the slippage table."""
    return {
        "amount": _size(fill.amount),
        "base_qty": _size(fill.base_qty),
        "quote_qty": _size(fill.quote_qty),
        "vwap": _price(fill.vwap),
        "slippage": _ratio(fill.slippage),
        "slippage_bps": _bps(fill.slippage_bps),
        "levels_consumed": fill.levels_consumed,
        "worst_price": _price(fill.worst_price),
        "complete": fill.complete,
    }


def _match_score(instrument: Instrument, needle: str) -> int | None:
    """Rank a pair against a search term; ``None`` means "no match".

    Exact beats prefix beats substring, and a hit on the pair name beats the
    same hit on the base coin, so searching "ETH" surfaces ETHUSDT before
    WETHUSDT.
    """
    if not needle:
        return 4
    if instrument.symbol == needle:
        return 0
    if instrument.base_coin == needle:
        return 1
    if instrument.symbol.startswith(needle):
        return 2
    if instrument.base_coin.startswith(needle):
        return 3
    if needle in instrument.symbol or needle in instrument.base_coin:
        return 4
    return None


def _port() -> int:
    raw = os.getenv("MCP_PORT", "8000")
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return 8000
    return port if 0 < port < 65536 else 8000


def _transport() -> str:
    """``MCP_TRANSPORT`` selects stdio (default) or streamable HTTP."""
    raw = (os.getenv("MCP_TRANSPORT") or "stdio").strip().lower()
    if raw in ("http", "streamable-http", "streamable_http", "streamablehttp"):
        return "streamable-http"
    if raw == "sse":
        return "sse"
    return "stdio"


def main() -> None:
    """Entry point used by ``python -m mcp_vwap_slippage`` and the console script."""
    build_server().run(transport=_transport())


if __name__ == "__main__":  # pragma: no cover - convenience for ``python server.py``
    main()
