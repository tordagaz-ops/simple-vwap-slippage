"""Live tests against the real Bybit public API.

Marked ``live`` so the default test run stays offline:

    pytest -m "not live"

Every test skips (rather than fails) when Bybit cannot be reached, because a
laptop with no connection is not a broken server. A ``BybitError`` is *not*
swallowed: that means the API answered and said no, which is a real bug.

Each test gets its own client and its own event loop, because an ``httpx``
connection pool is bound to the loop that created it and reusing one across
``asyncio.run`` calls fails on Windows with "Event loop is closed".
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

import pytest

from mcp_vwap_slippage.bybit import (
    ALLOWED_LIMITS,
    BybitClient,
    BybitError,
    check_constraints,
    compute_fill,
    snap_limit,
    slippage_curve,
)
from mcp_vwap_slippage.core import UpstreamError

pytestmark = [pytest.mark.live]

BTC = "BTCUSDT"
ETH = "ETHUSDT"

Work = Callable[[BybitClient], Awaitable[Any]]


def _run(work: Work) -> Any:
    """Run ``work`` with a fresh client in a fresh loop, skipping when offline."""

    async def run() -> Any:
        client = BybitClient()
        try:
            return await work(client)
        finally:
            await client.aclose()

    try:
        return asyncio.run(run())
    except UpstreamError as exc:  # pragma: no cover - depends on the network
        pytest.skip(f"Bybit unreachable: {exc}")


# --------------------------------------------------------------------------- #
# Order book
# --------------------------------------------------------------------------- #


def test_live_book_has_both_sides():
    book = _run(lambda client: client.book(BTC, 5))
    assert len(book.bids) == 5
    assert len(book.asks) == 5
    assert book.symbol == BTC


def test_live_book_is_not_crossed():
    book = _run(lambda client: client.book(BTC, 5))
    assert book.best_bid < book.best_ask


def test_live_bids_descend_and_asks_ascend():
    book = _run(lambda client: client.book(BTC, 25))
    bid_prices = [level.price for level in book.bids]
    ask_prices = [level.price for level in book.asks]
    assert bid_prices == sorted(bid_prices, reverse=True)
    assert ask_prices == sorted(ask_prices)


def test_live_book_has_no_empty_levels():
    book = _run(lambda client: client.book(BTC, 100))
    assert all(level.size > 0 for level in book.bids)
    assert all(level.size > 0 for level in book.asks)
    assert all(level.price > 0 for level in book.bids)


def test_live_liquidity_is_all_on_one_side_of_the_spread():
    book = _run(lambda client: client.book(BTC, 50))
    assert max(level.price for level in book.bids) <= book.mid
    assert min(level.price for level in book.asks) >= book.mid


def test_live_spread_is_a_few_basis_points():
    book = _run(lambda client: client.book(BTC, 5))
    # Bitcoin on Bybit is one of the tightest books anywhere; a spread above
    # 50 bps would mean the feed is wrong, not that the market moved.
    assert 0 < book.spread_bps < 50


def test_live_the_limit_parameter_is_honoured():
    async def work(client: BybitClient) -> list[int]:
        widths = []
        for width in (5, 25, 50):
            book = await client.book(BTC, width)
            assert len(book.bids) == width
            widths.append(len(book.asks))
        return widths

    assert _run(work) == [5, 25, 50]


def test_live_a_huge_limit_is_snapped_to_a_served_width():
    book = _run(lambda client: client.book(BTC, 1000))
    assert 200 <= len(book.bids) <= 1000
    assert snap_limit(1000) in ALLOWED_LIMITS


def test_live_the_book_is_cached_within_its_ttl():
    async def twice(client):
        first = await client.book(BTC, 25)
        second = await client.book(BTC, 25)
        return first.timestamp, second.timestamp

    async def work(client: BybitClient) -> tuple[int | None, int | None]:
        cached = BybitClient(book_ttl=30.0)
        try:
            return await twice(cached)
        finally:
            await cached.aclose()

    first, second = _run(work)
    assert first is not None
    assert first == second


def test_live_a_lowercase_symbol_works():
    # Bybit itself rejects btcusdt; the client upper-cases before sending.
    book = _run(lambda client: client.book("btcusdt", 5))
    assert book.symbol == BTC
    assert book.best_bid > 0


def test_live_an_unknown_symbol_is_classified():
    with pytest.raises(BybitError) as caught:
        _run(lambda client: client.book("NOTACOINUSDT", 5))
    assert caught.value.code == "unknown_symbol"


# --------------------------------------------------------------------------- #
# Instruments and tickers
# --------------------------------------------------------------------------- #


def test_live_the_instrument_list_covers_the_market():
    instruments = _run(lambda client: client.instruments())
    assert len(instruments) > 100
    assert BTC in instruments


def test_live_bitcoin_is_trading_with_its_rules():
    instrument = _run(lambda client: client.instrument(BTC))
    assert instrument is not None
    assert instrument.trading is True
    assert instrument.base_coin == "BTC"
    assert instrument.quote_coin == "USDT"
    assert instrument.tick is not None and instrument.tick > 0
    assert instrument.min_qty is not None and instrument.min_qty > 0
    assert instrument.min_notional is not None and instrument.min_notional > 0


def test_live_turnover_is_available_for_ranking():
    tickers = _run(lambda client: client.tickers())
    assert BTC in tickers
    tick = tickers[BTC]
    assert tick.turnover_24h is not None and tick.turnover_24h > 0
    assert tick.last_price is not None and tick.last_price > 0


# --------------------------------------------------------------------------- #
# VWAP and slippage
# --------------------------------------------------------------------------- #


def test_live_a_small_buy_prices_near_the_ask():
    book = _run(lambda client: client.book(BTC, 50))
    fill = compute_fill(book, "buy", 1_000.0, "quote")
    assert fill.complete is True
    assert fill.vwap is not None
    # vwap is quote_qty / base_qty and lands a few ulp below the ask when the
    # order fills inside one level (61899.899999999994 vs 61899.9). Compare with
    # a relative slack instead of demanding exact float equality.
    assert book.best_ask * (1 - 1e-9) <= fill.vwap <= book.best_ask * 1.01
    # slippage is vwap / reference - 1, so a single-level fill can be a few ulp
    # negative (-1.17e-16); that is float noise, not a fill below the ask.
    assert -1e-9 <= fill.slippage < 0.01


def test_live_a_small_sell_prices_near_the_bid():
    book = _run(lambda client: client.book(BTC, 50))
    fill = compute_fill(book, "sell", 0.001, "base")
    assert fill.complete is True
    assert fill.vwap is not None
    assert book.best_bid * 0.99 <= fill.vwap <= book.best_bid
    assert 0 <= fill.slippage < 0.01


def test_live_the_vwap_of_a_base_and_a_quote_order_agree():
    book = _run(lambda client: client.book(BTC, 50))
    quote_fill = compute_fill(book, "buy", 1_000.0, "quote")
    base_fill = compute_fill(book, "buy", quote_fill.base_qty, "base")
    assert base_fill.vwap == pytest.approx(quote_fill.vwap, rel=1e-9)


def test_live_slippage_never_decreases_with_size():
    book = _run(lambda client: client.book(ETH, 200))
    curve = slippage_curve(book, "buy", [100.0, 10_000.0, 100_000.0, 1_000_000.0])
    slips = [point.slippage for point in curve if point.slippage is not None]
    assert slips == sorted(slips)


def test_live_a_bigger_order_costs_strictly_more():
    book = _run(lambda client: client.book(ETH, 200))
    small = compute_fill(book, "buy", 1_000.0, "quote")
    large = compute_fill(book, "buy", 200_000.0, "quote")
    assert large.slippage > small.slippage


def test_live_the_book_totals_match_the_levels():
    book = _run(lambda client: client.book(BTC, 100))
    assert sum(level.notional for level in book.bids) == pytest.approx(
        sum(level.price * level.size for level in book.bids)
    )


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #


def test_live_a_tiny_order_breaks_the_minimum():
    async def work(client: BybitClient):
        instrument = await client.instrument(BTC)
        assert instrument is not None
        return check_constraints(instrument, quantity=1e-12)

    issues = _run(work)
    assert "min_quantity" in {issue.code for issue in issues}


def test_live_a_normal_order_passes_every_rule():
    async def work(client: BybitClient):
        instrument = await client.instrument(BTC)
        assert instrument is not None
        quantity = max(instrument.min_qty or 0.0, 0.001)
        return check_constraints(instrument, quantity=quantity)

    assert _run(work) == ()


def test_live_a_price_off_the_tick_is_refused():
    async def work(client: BybitClient):
        instrument = await client.instrument(BTC)
        assert instrument is not None
        tick = instrument.tick or 0.01
        return check_constraints(instrument, quantity=0.001, price=100.0 + tick / 3)

    issues = _run(work)
    assert "tick_size" in {issue.code for issue in issues}
