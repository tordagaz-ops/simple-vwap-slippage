"""Fixtures, a mocked HTTP layer and an in-memory MCP session.

Every payload builder here reproduces the exact wire format Bybit serves:
prices and sizes are **strings**, envelope codes are numbers, and errors
arrive with ``HTTP 200`` and a non-zero ``retCode``. Faking that faithfully is
what makes the parser tests meaningful.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import parse_qs

import httpx
from mcp.shared.memory import create_connected_server_and_client_session

from mcp_vwap_slippage.bybit import (
    BASE_URL,
    BOOK_PATH,
    INSTRUMENTS_PATH,
    TICKERS_PATH,
    BybitClient,
)
from mcp_vwap_slippage.core import HttpClient
from mcp_vwap_slippage.i18n import Locale
from mcp_vwap_slippage.server import build_server

__all__ = [
    "STANDARD_ASKS",
    "STANDARD_BIDS",
    "STANDARD_INSTRUMENTS",
    "book_payload",
    "bybit_handler",
    "call",
    "call_raw",
    "error_payload",
    "instrument_row",
    "instruments_payload",
    "levels",
    "make_client",
    "result_data",
    "session",
    "standard_client",
    "ticker_row",
    "tickers_payload",
    "tool_names",
    "tool_specs",
]


# --------------------------------------------------------------------------- #
# Wire-format builders
# --------------------------------------------------------------------------- #


def levels(pairs: Iterable[Sequence[Any]]) -> list[list[str]]:
    """``[(price, size), ...]`` as the string pairs Bybit actually sends."""
    return [[str(price), str(size)] for price, size in pairs]


def book_payload(
    symbol: str = "BTCUSDT",
    bids: Iterable[Sequence[Any]] = (),
    asks: Iterable[Sequence[Any]] = (),
    *,
    ts: int = 1_763_000_000_000,
    update_id: int = 412_771,
    seq: int = 9_004_112,
) -> dict[str, Any]:
    """A ``/v5/market/orderbook`` response."""
    return {
        "retCode": 0,
        "retMsg": "OK",
        "result": {
            "s": symbol,
            "b": levels(bids),
            "a": levels(asks),
            "ts": ts,
            "u": update_id,
            "seq": seq,
            "cts": ts,
        },
        "retExtInfo": {},
        "time": ts,
    }


def instrument_row(
    symbol: str,
    base: str,
    quote: str,
    *,
    status: str = "Trading",
    tick: str = "0.01",
    base_precision: str = "0.000001",
    quote_precision: str = "0.01",
    min_qty: str = "0.000001",
    max_qty: str = "100",
    min_amt: str = "1",
    max_amt: str = "1000000",
    max_market_qty: str | None = "50",
    max_limit_qty: str | None = "100",
) -> dict[str, Any]:
    """One entry of ``/v5/market/instruments-info``."""
    row: dict[str, Any] = {
        "symbol": symbol,
        "baseCoin": base,
        "quoteCoin": quote,
        "status": status,
        "lotSizeFilter": {
            "basePrecision": base_precision,
            "quotePrecision": quote_precision,
            "minOrderQty": min_qty,
            "maxOrderQty": max_qty,
            "minOrderAmt": min_amt,
            "maxOrderAmt": max_amt,
        },
        "priceFilter": {"tickSize": tick},
        "riskParameters": {"limitParameter": "0.5", "marketParameter": "0.5"},
        "marginTrading": "both",
        "stTag": "0",
    }
    if max_market_qty is not None:
        row["lotSizeFilter"]["maxMarketOrderQty"] = max_market_qty
    if max_limit_qty is not None:
        row["lotSizeFilter"]["maxLimitOrderQty"] = max_limit_qty
    return row


def instruments_payload(
    rows: Iterable[Mapping[str, Any]],
    *,
    cursor: str = "",
    category: str = "spot",
) -> dict[str, Any]:
    """A ``/v5/market/instruments-info`` response, optionally more pages."""
    return {
        "retCode": 0,
        "retMsg": "OK",
        "result": {
            "category": category,
            "list": list(rows),
            "nextPageCursor": cursor,
        },
        "retExtInfo": {},
        "time": 1_763_000_000_000,
    }


def ticker_row(
    symbol: str,
    *,
    last: str = "95000",
    turnover: str = "1000000",
    volume: str = "10",
    change: str = "0.01",
) -> dict[str, Any]:
    """One entry of ``/v5/market/tickers``."""
    return {
        "symbol": symbol,
        "lastPrice": last,
        "indexPrice": "",
        "markPrice": "",
        "prevPrice24h": last,
        "price24hPcnt": change,
        "highPrice24h": last,
        "lowPrice24h": last,
        "prevPrice1h": last,
        "openInterest": "",
        "openInterestValue": "",
        "turnover24h": turnover,
        "volume24h": volume,
        "bid1Price": last,
        "bid1Size": "1",
        "ask1Price": last,
        "ask1Size": "1",
    }


def tickers_payload(
    rows: Iterable[Mapping[str, Any]],
    *,
    category: str = "spot",
) -> dict[str, Any]:
    """A ``/v5/market/tickers`` response."""
    return {
        "retCode": 0,
        "retMsg": "OK",
        "result": {"category": category, "list": list(rows)},
        "retExtInfo": {},
        "time": 1_763_000_000_000,
    }


def error_payload(ret_code: int = 10001, ret_msg: str = "Not supported symbols") -> dict[str, Any]:
    """The shape of a Bybit refusal: HTTP 200 with a non-zero ``retCode``."""
    return {
        "retCode": ret_code,
        "retMsg": ret_msg,
        "result": {},
        "retExtInfo": {},
        "time": 1_763_000_000_000,
    }


# --------------------------------------------------------------------------- #
# Standard fixtures
# --------------------------------------------------------------------------- #

#: Five levels a side around 95 000, with notionals that grow with depth so
#: bigger orders always reach further into the book.
STANDARD_BIDS: tuple[tuple[str, str], ...] = (
    ("95000.00", "0.50"),  # 47 500.00
    ("94990.00", "1.20"),  # 113 988.00
    ("94980.00", "2.50"),  # 237 450.00
    ("94970.00", "4.00"),  # 379 880.00
    ("94960.00", "8.00"),  # 759 680.00
)

STANDARD_ASKS: tuple[tuple[str, str], ...] = (
    ("95010.00", "0.40"),  # 38 004.00
    ("95020.00", "1.00"),  # 95 020.00
    ("95030.00", "2.00"),  # 190 060.00
    ("95040.00", "4.00"),  # 380 160.00
    ("95050.00", "7.50"),  # 712 875.00
)

STANDARD_INSTRUMENTS: tuple[dict[str, Any], ...] = (
    instrument_row("BTCUSDT", "BTC", "USDT"),
    instrument_row("ETHUSDT", "ETH", "USDT", tick="0.01", min_qty="0.0001"),
    instrument_row("ETHUSDC", "ETH", "USDC", tick="0.01", min_qty="0.0001"),
    instrument_row("PEPEUSDT", "PEPE", "USDT", tick="0.0000001", min_qty="1000"),
    instrument_row("SOLBTC", "SOL", "BTC", tick="0.000001", min_qty="0.01"),
)


# --------------------------------------------------------------------------- #
# Mocked transport
# --------------------------------------------------------------------------- #

_EMPTY_ROUTES: dict[str, Callable[[str, dict[str, str]], dict[str, Any]]] = {
    BOOK_PATH: lambda symbol, params: book_payload(
        symbol or "BTCUSDT", STANDARD_BIDS, STANDARD_ASKS
    ),
    INSTRUMENTS_PATH: lambda symbol, params: instruments_payload(STANDARD_INSTRUMENTS),
    TICKERS_PATH: lambda symbol, params: tickers_payload(
        [ticker_row(row["symbol"]) for row in STANDARD_INSTRUMENTS]
    ),
}


def _resolve(
    source: Any,
    path: str,
    symbol: str,
    cursor: str,
) -> dict[str, Any]:
    """Pick the payload for one request.

    ``source`` may be a payload, a callable ``(symbol, params) -> payload``, or
    a mapping keyed by symbol (or by cursor for paginated instruments).
    """
    if source is None:
        return _EMPTY_ROUTES[path](symbol, {})
    if callable(source):
        return source(symbol, {"cursor": cursor})
    if isinstance(source, dict) and "retCode" in source:
        return source
    key = cursor if path == INSTRUMENTS_PATH and cursor else symbol
    if isinstance(source, dict):
        found = source.get(key)
        if found is not None:
            return found
    return _EMPTY_ROUTES[path](symbol, {})


def bybit_handler(
    *,
    book: Any = None,
    instruments: Any = None,
    tickers: Any = None,
    calls: list[httpx.Request] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Build a ``MockTransport`` handler that answers Bybit's three endpoints."""

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        path = request.url.path
        params = {key: values[-1] for key, values in parse_qs(request.url.query.decode()).items()}
        if path not in _EMPTY_ROUTES:
            return httpx.Response(
                404, json={"retCode": 10019, "retMsg": "unknown route", "result": {}}
            )
        source = {BOOK_PATH: book, INSTRUMENTS_PATH: instruments, TICKERS_PATH: tickers}[path]
        payload = _resolve(source, path, params.get("symbol", ""), params.get("cursor", ""))
        return httpx.Response(200, json=payload)

    return handler


def make_client(
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    *,
    book_ttl: float = 0.0,
    instruments_ttl: float = 0.0,
    tickers_ttl: float = 0.0,
    attempts: int = 2,
) -> BybitClient:
    """A :class:`BybitClient` wired to ``handler`` instead of the network.

    Every TTL defaults to zero so each call really hits the handler and a test
    can count requests; the caching tests opt in explicitly.
    """
    transport = httpx.MockTransport(handler or bybit_handler())
    http = HttpClient(
        BASE_URL,
        attempts=attempts,
        base_delay=0.0,
        max_delay=0.0,
        transport=transport,
    )
    return BybitClient(
        http,
        book_ttl=book_ttl,
        instruments_ttl=instruments_ttl,
        tickers_ttl=tickers_ttl,
    )


def standard_client(**kwargs: Any) -> BybitClient:
    """A client answering the standard fixtures."""
    return make_client(bybit_handler(), **kwargs)


# --------------------------------------------------------------------------- #
# MCP glue
# --------------------------------------------------------------------------- #


def result_data(result: Any) -> dict[str, Any]:
    """Decode a CallToolResult into the plain dict the model receives."""
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict) and structured:
        if set(structured) == {"result"} and isinstance(structured["result"], dict):
            return structured["result"]
        return structured
    text = "".join(
        getattr(block, "text", "")
        for block in getattr(result, "content", [])
        if getattr(block, "type", "") == "text"
    )
    return json.loads(text)


@asynccontextmanager
async def session(locale: str = "en", client: BybitClient | None = None):
    """An in-memory MCP session against a freshly built server."""
    server = build_server(Locale(locale), client if client is not None else standard_client())
    async with create_connected_server_and_client_session(server) as connected:
        yield connected


def call_raw(
    tool: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    locale: str = "en",
    client: BybitClient | None = None,
) -> Any:
    """Call one tool through a real MCP session and return the raw result."""

    async def run() -> Any:
        async with session(locale, client) as connected:
            return await connected.call_tool(tool, dict(arguments or {}))

    return asyncio.run(run())


def call(
    tool: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    locale: str = "en",
    client: BybitClient | None = None,
) -> dict[str, Any]:
    """Call one tool and decode the payload a model would receive."""
    return result_data(call_raw(tool, arguments, locale=locale, client=client))


def tool_names(*, locale: str = "en") -> list[str]:
    """Registered tool names, in declaration order."""

    async def run() -> list[str]:
        server = build_server(Locale(locale), standard_client())
        return [tool.name for tool in await server.list_tools()]

    return asyncio.run(run())


def tool_specs(*, locale: str = "en") -> dict[str, Any]:
    """Registered tools keyed by name, for schema assertions."""

    async def run() -> dict[str, Any]:
        server = build_server(Locale(locale), standard_client())
        return {tool.name: tool for tool in await server.list_tools()}

    return asyncio.run(run())
