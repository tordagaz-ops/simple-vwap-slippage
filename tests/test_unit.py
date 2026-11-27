"""Unit tests: parsing, VWAP arithmetic, rule checking, tools and i18n.

Nothing here touches the network. The HTTP layer is a ``MockTransport`` that
serves the exact payload shapes Bybit returns, and the tools are exercised
through a real in-memory MCP session rather than by calling the closures
directly, so the schemas and the structured-content wrapping are covered too.
"""

from __future__ import annotations

import asyncio
import math
import re
from pathlib import Path

import httpx
import pytest

from mcp_vwap_slippage.bybit import (
    ALLOWED_LIMITS,
    Book,
    BybitError,
    BybitClient,
    Fill,
    Instrument,
    Level,
    check_constraints,
    compute_fill,
    depth_summary,
    normalise_symbol,
    parse_book,
    parse_instruments,
    parse_levels,
    parse_tickers,
    round_to_tick,
    snap_limit,
    slippage_curve,
)
from mcp_vwap_slippage.core import TTLCache, err, fmt_pct, ms_to_iso, round_or_none
from mcp_vwap_slippage.i18n import (
    DEFAULT_LOCALE,
    MESSAGES,
    SUPPORTED_LOCALES,
    Locale,
    detect_locale,
)

from .helpers import (
    STANDARD_ASKS,
    STANDARD_BIDS,
    STANDARD_INSTRUMENTS,
    book_payload,
    bybit_handler,
    call,
    call_raw,
    error_payload,
    instrument_row,
    instruments_payload,
    levels,
    make_client,
    result_data,
    session,
    standard_client,
    ticker_row,
    tickers_payload,
    tool_names,
    tool_specs,
)

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "mcp_vwap_slippage"

# Notionals of the standard fixture, used to size orders that stop at a known
# depth instead of hard-coding magic numbers in a dozen tests.
ASK_NOTIONALS = [95010.0 * 0.40, 95020.0 * 1.00, 95030.0 * 2.00, 95040.0 * 4.00, 95050.0 * 7.50]
BID_NOTIONALS = [95000.0 * 0.50, 94990.0 * 1.20, 94980.0 * 2.50, 94970.0 * 4.00, 94960.0 * 8.00]


def standard_book() -> Book:
    """The fixture book as a :class:`Book`, for the arithmetic tests."""
    return parse_book(book_payload(bids=STANDARD_BIDS, asks=STANDARD_ASKS))


# --------------------------------------------------------------------------- #
# Level and book parsing
# --------------------------------------------------------------------------- #


def test_parse_levels_keeps_bids_in_descending_price_order():
    raw = [["100", "1"], ["102", "1"], ["101", "1"]]
    parsed = parse_levels(raw, descending=True)
    assert [level.price for level in parsed] == [102.0, 101.0, 100.0]


def test_parse_levels_keeps_asks_in_ascending_price_order():
    raw = [["102", "1"], ["100", "1"], ["101", "1"]]
    parsed = parse_levels(raw, descending=False)
    assert [level.price for level in parsed] == [100.0, 101.0, 102.0]


def test_parse_levels_drops_rows_it_cannot_use_instead_of_raising():
    raw = [
        ["100", "1"],
        ["101"],  # one element
        ["abc", "1"],  # price is not a number
        ["102", "xyz"],  # size is not a number
        ["0", "5"],  # zero price
        ["103", "0"],  # zero size
        ["104", "-2"],  # negative size
        ["-105", "1"],  # negative price
        ["106", "inf"],  # infinity
        ["107", "nan"],  # NaN
        "not-a-row",
        None,
    ]
    parsed = parse_levels(raw, descending=True)
    assert [level.price for level in parsed] == [100.0]


def test_parse_levels_returns_nothing_for_a_non_sequence():
    assert parse_levels("nonsense", descending=True) == ()
    assert parse_levels(None, descending=False) == ()


def test_level_notional_multiplies_price_by_size():
    assert Level(price=2.5, size=4.0).notional == pytest.approx(10.0)


def test_parse_book_reads_the_metadata_too():
    book = parse_book(book_payload(ts=1_700_000_000_000, update_id=77, seq=88))
    assert book.symbol == "BTCUSDT"
    assert book.timestamp == 1_700_000_000_000
    assert book.update_id == 77
    assert book.sequence == 88


def test_parse_book_touches_both_sides_of_the_standard_fixture():
    book = standard_book()
    assert book.best_bid == 95000.0
    assert book.best_ask == 95010.0
    assert book.mid == pytest.approx(95005.0)
    assert book.spread == pytest.approx(10.0)
    assert book.spread_bps == pytest.approx(10.0 / 95005.0 * 10_000)


def test_parse_book_handles_a_completely_empty_book():
    book = parse_book(book_payload(bids=[], asks=[]))
    assert book.empty is True
    assert book.best_bid is None
    assert book.best_ask is None
    assert book.mid is None
    assert book.spread_bps is None


def test_parse_book_reports_a_half_empty_book_as_not_empty():
    book = parse_book(book_payload(bids=[], asks=[("100", "1")]))
    assert book.empty is False
    assert book.best_bid is None
    assert book.mid is None
    assert book.spread is None


def test_parse_book_rejects_an_unsupported_symbol():
    with pytest.raises(BybitError) as caught:
        parse_book(error_payload(10001, "Not supported symbols"))
    assert caught.value.code == "unknown_symbol"
    assert caught.value.detail == "Not supported symbols"


def test_parse_book_maps_a_missing_parameter_message():
    with pytest.raises(BybitError) as caught:
        parse_book(error_payload(10001, "Parameter symbol [string] missing!"))
    assert caught.value.code == "missing_param"


def test_parse_book_maps_a_bad_limit_message():
    with pytest.raises(BybitError) as caught:
        parse_book(error_payload(10001, "Param limit should be number."))
    assert caught.value.code == "invalid_limit"


def test_parse_book_falls_back_to_a_generic_rejection():
    with pytest.raises(BybitError) as caught:
        parse_book(error_payload(10002, "Whatever went wrong"))
    assert caught.value.code == "upstream_rejected"
    assert caught.value.context["ret_code"] == 10002


def test_parse_book_rejects_a_body_that_is_not_an_object():
    with pytest.raises(BybitError) as caught:
        parse_book(["not", "an", "object"])
    assert caught.value.code == "bad_payload"


def test_parse_book_rejects_a_body_without_a_return_code():
    with pytest.raises(BybitError) as caught:
        parse_book({"result": {}})
    assert caught.value.code == "bad_payload"


def test_parse_book_rejects_a_non_numeric_return_code():
    with pytest.raises(BybitError) as caught:
        parse_book({"retCode": "zero", "retMsg": "OK", "result": {}})
    assert caught.value.code == "bad_payload"


def test_parse_book_rejects_a_result_that_is_not_an_object():
    with pytest.raises(BybitError) as caught:
        parse_book({"retCode": 0, "retMsg": "OK", "result": "nope"})
    assert caught.value.code == "bad_payload"


def test_parse_book_accepts_a_numeric_string_for_the_timestamp():
    payload = book_payload()
    payload["result"]["ts"] = "1700000000000"
    assert parse_book(payload).timestamp == 1_700_000_000_000


# --------------------------------------------------------------------------- #
# Instrument and ticker parsing
# --------------------------------------------------------------------------- #


def test_parse_instruments_keeps_precision_strings_verbatim():
    parsed = parse_instruments(instruments_payload(STANDARD_INSTRUMENTS))
    btc = parsed["BTCUSDT"]
    assert btc.base_precision == "0.000001"
    assert btc.tick_size == "0.01"
    assert btc.min_order_qty == "0.000001"
    # A float round-trip would have turned "0.000001" into 1e-06 and lost the
    # trailing zeros a caller needs to count decimals.
    assert isinstance(btc.tick_size, str)


def test_parse_instruments_exposes_numeric_helpers():
    btc = parse_instruments(instruments_payload(STANDARD_INSTRUMENTS))["BTCUSDT"]
    assert btc.min_qty == 0.000001
    assert btc.max_qty == 100.0
    assert btc.min_notional == 1.0
    assert btc.max_notional == 1_000_000.0
    assert btc.tick == 0.01


def test_parse_instruments_counts_decimals_from_the_precision_string():
    btc = parse_instruments(instruments_payload(STANDARD_INSTRUMENTS))["BTCUSDT"]
    assert btc.qty_decimals == 6
    assert btc.price_decimals == 2


def test_parse_instruments_returns_zero_decimals_for_an_integer_precision():
    row = instrument_row("FOOUSDT", "FOO", "USDT", tick="1", base_precision="1")
    parsed = parse_instruments(instruments_payload([row]))
    assert parsed["FOOUSDT"].price_decimals == 0
    assert parsed["FOOUSDT"].qty_decimals == 0


def test_parse_instruments_ignores_a_row_without_a_symbol():
    rows = [instrument_row("BTCUSDT", "BTC", "USDT"), {"symbol": "", "baseCoin": "X"}]
    assert list(parse_instruments(instruments_payload(rows))) == ["BTCUSDT"]


def test_parse_instruments_uppercases_the_symbol():
    rows = [instrument_row("btcusdt", "BTC", "USDT")]
    assert list(parse_instruments(instruments_payload(rows))) == ["BTCUSDT"]


def test_parse_instruments_survives_a_row_with_no_filters():
    rows = [{"symbol": "BARUSDT", "baseCoin": "BAR", "quoteCoin": "USDT"}]
    parsed = parse_instruments(instruments_payload(rows))["BARUSDT"]
    assert parsed.min_qty is None
    assert parsed.tick is None
    assert parsed.qty_decimals is None


def test_parse_instruments_rejects_an_empty_list():
    with pytest.raises(BybitError) as caught:
        parse_instruments(instruments_payload([]))
    assert caught.value.code == "bad_payload"


def test_parse_instruments_rejects_a_result_without_a_list():
    with pytest.raises(BybitError) as caught:
        parse_instruments({"retCode": 0, "retMsg": "OK", "result": {}})
    assert caught.value.code == "bad_payload"


def test_instrument_trading_flag_reads_the_status():
    rows = [
        instrument_row("AAAUSDT", "AAA", "USDT", status="Trading"),
        instrument_row("BBBUSDT", "BBB", "USDT", status="PreLaunch"),
    ]
    parsed = parse_instruments(instruments_payload(rows))
    assert parsed["AAAUSDT"].trading is True
    assert parsed["BBBUSDT"].trading is False


def test_parse_tickers_reads_the_rolling_summary():
    parsed = parse_tickers(
        tickers_payload(
            [ticker_row("BTCUSDT", last="95000", turnover="5000000", volume="52.6", change="0.0123")]
        )
    )
    tick = parsed["BTCUSDT"]
    assert tick.last_price == 95_000.0
    assert tick.turnover_24h == 5_000_000.0
    assert tick.volume_24h == 52.6
    assert tick.change_24h == 0.0123


def test_parse_tickers_drops_rows_it_cannot_name():
    parsed = parse_tickers(
        tickers_payload([ticker_row("BTCUSDT"), {"lastPrice": "1", "turnover24h": "2"}])
    )
    assert list(parsed) == ["BTCUSDT"]


def test_parse_tickers_rejects_an_empty_list():
    with pytest.raises(BybitError) as caught:
        parse_tickers(tickers_payload([]))
    assert caught.value.code == "bad_payload"


# --------------------------------------------------------------------------- #
# Symbol and limit normalisation
# --------------------------------------------------------------------------- #


def test_normalise_symbol_uppercases_and_trims():
    assert normalise_symbol("  btcusdt ") == "BTCUSDT"


def test_normalise_symbol_rejects_junk():
    assert normalise_symbol("") is None
    assert normalise_symbol("   ") is None
    assert normalise_symbol(None) is None
    assert normalise_symbol(42) is None
    assert normalise_symbol("BTC USDT") is None
    assert normalise_symbol("Ж") is None
    assert normalise_symbol("X" * 33) is None


def test_normalise_symbol_allows_the_separators_bybit_uses():
    assert normalise_symbol("1000pepe_usdt") == "1000PEPE_USDT"


def test_snap_limit_rounds_up_to_a_width_bybit_serves():
    assert snap_limit(1) == 1
    assert snap_limit(2) == 5
    assert snap_limit(3) == 5
    assert snap_limit(7) == 25
    assert snap_limit(20) == 25
    assert snap_limit(25) == 25
    assert snap_limit(120) == 200
    assert snap_limit(200) == 200


def test_snap_limit_clamps_out_of_range_values():
    assert snap_limit(0) == 1
    assert snap_limit(-5) == 1
    assert snap_limit(5000) == ALLOWED_LIMITS[-1]


def test_snap_limit_never_returns_an_unsupported_width():
    for width in range(-3, 1200):
        assert snap_limit(width) in ALLOWED_LIMITS


# --------------------------------------------------------------------------- #
# VWAP arithmetic
# --------------------------------------------------------------------------- #


def test_buying_by_quote_spends_exactly_the_requested_amount():
    book = standard_book()
    fill = compute_fill(book, "buy", 1_000.0, "quote")
    assert fill.complete is True
    assert fill.quote_qty == pytest.approx(1_000.0)
    assert fill.filled == pytest.approx(1_000.0)


def test_a_buy_that_fits_the_touch_prices_at_the_best_ask():
    book = standard_book()
    fill = compute_fill(book, "buy", 1_000.0, "quote")
    assert fill.vwap == pytest.approx(95_010.0)
    assert fill.slippage == pytest.approx(0.0, abs=1e-12)
    assert fill.levels_consumed == 1


def test_a_buy_crossing_two_levels_prices_between_them():
    book = standard_book()
    fill = compute_fill(book, "buy", 100_000.0, "quote")
    spent_on_first = ASK_NOTIONALS[0]
    base = 0.40 + (100_000.0 - spent_on_first) / 95_020.0
    assert fill.complete is True
    assert fill.levels_consumed == 2
    assert fill.base_qty == pytest.approx(base)
    assert fill.vwap == pytest.approx(100_000.0 / base)
    assert 95_010.0 < fill.vwap < 95_020.0


def test_the_vwap_is_always_worse_than_the_touch_for_a_crossing_buy():
    book = standard_book()
    fill = compute_fill(book, "buy", 100_000.0, "quote")
    assert fill.slippage > 0.0
    assert fill.slippage_bps == pytest.approx(fill.slippage * 10_000.0)


def test_buying_by_base_spends_the_matching_quote_amount():
    book = standard_book()
    fill = compute_fill(book, "buy", 0.001, "base")
    assert fill.complete is True
    assert fill.base_qty == pytest.approx(0.001)
    assert fill.filled == pytest.approx(0.001)
    assert fill.quote_qty == pytest.approx(0.001 * 95_010.0)
    assert fill.vwap == pytest.approx(95_010.0)


def test_selling_by_base_prices_at_the_best_bid():
    book = standard_book()
    fill = compute_fill(book, "sell", 0.5, "base")
    assert fill.complete is True
    assert fill.vwap == pytest.approx(95_000.0)
    assert fill.slippage == pytest.approx(0.0, abs=1e-12)


def test_a_sell_crossing_two_levels_slips_below_the_best_bid():
    book = standard_book()
    fill = compute_fill(book, "sell", 1.0, "base")
    # 0.5 at 95 000 plus 0.5 at 94 990.
    assert fill.quote_qty == pytest.approx(47_500.0 + 47_495.0)
    assert fill.vwap == pytest.approx(94_995.0)
    assert fill.slippage > 0.0
    assert fill.levels_consumed == 2


def test_selling_by_quote_receives_the_requested_amount():
    book = standard_book()
    fill = compute_fill(book, "sell", 50_000.0, "quote")
    assert fill.complete is True
    assert fill.quote_qty == pytest.approx(50_000.0)
    assert fill.filled == pytest.approx(50_000.0)
    # 47 500 from the touch, the rest one level down.
    expected_base = 0.5 + (50_000.0 - 47_500.0) / 94_990.0
    assert fill.base_qty == pytest.approx(expected_base)


def test_a_buy_bigger_than_the_book_is_a_partial_fill():
    book = standard_book()
    fill = compute_fill(book, "buy", 2_000_000.0, "quote")
    assert fill.complete is False
    assert fill.reason == "insufficient_depth"
    assert fill.levels_consumed == len(STANDARD_ASKS)
    assert fill.quote_qty == pytest.approx(sum(ASK_NOTIONALS))
    assert fill.filled < 2_000_000.0


def test_a_sell_bigger_than_the_book_is_a_partial_fill():
    book = standard_book()
    fill = compute_fill(book, "sell", 20.0, "base")
    assert fill.complete is False
    assert fill.base_qty == pytest.approx(16.2)
    assert fill.worst_price == pytest.approx(94_960.0)


def test_an_order_that_exactly_drains_the_book_still_completes():
    book = standard_book()
    # Quote-sized orders consume whole levels, so the total notional is exact.
    fill = compute_fill(book, "buy", sum(ASK_NOTIONALS), "quote")
    assert fill.complete is True
    assert fill.levels_consumed == len(STANDARD_ASKS)


def test_a_base_sized_order_that_exactly_drains_the_book_completes():
    book = standard_book()
    fill = compute_fill(book, "sell", 16.2, "base")
    assert fill.complete is True
    assert fill.levels_consumed == len(STANDARD_BIDS)


def test_an_empty_side_reports_an_empty_book_rather_than_zero():
    book = parse_book(book_payload(bids=[], asks=[]))
    fill = compute_fill(book, "buy", 100.0, "quote")
    assert fill.reason == "empty_book"
    assert fill.complete is False
    assert fill.vwap is None
    assert fill.slippage is None
    assert fill.levels_consumed == 0
    assert fill.reference_price is None


def test_a_one_sided_book_still_prices_the_side_it_has():
    book = parse_book(book_payload(bids=[("100", "5")], asks=[]))
    assert compute_fill(book, "buy", 10.0, "quote").reason == "empty_book"
    sell = compute_fill(book, "sell", 1.0, "base")
    assert sell.vwap == pytest.approx(100.0)


def test_the_worst_price_is_the_deepest_level_touched():
    book = standard_book()
    fill = compute_fill(book, "buy", 100_000.0, "quote")
    assert fill.worst_price == pytest.approx(95_020.0)


def test_compute_fill_rejects_a_bad_side():
    with pytest.raises(ValueError):
        compute_fill(standard_book(), "hold", 100.0)


def test_compute_fill_rejects_a_bad_unit():
    with pytest.raises(ValueError):
        compute_fill(standard_book(), "buy", 100.0, "satoshis")


@pytest.mark.parametrize("amount", [0.0, -1.0, math.inf, math.nan])
def test_compute_fill_rejects_a_non_positive_amount(amount):
    with pytest.raises(ValueError):
        compute_fill(standard_book(), "buy", amount)


def test_slippage_curve_prices_every_size_against_the_same_book():
    book = standard_book()
    curve = slippage_curve(book, "buy", [1_000.0, 100_000.0, 500_000.0])
    assert [point.amount for point in curve] == [1_000.0, 100_000.0, 500_000.0]
    # Slippage must grow with size on a book with finite depth.
    assert curve[0].slippage < curve[1].slippage < curve[2].slippage
    assert curve[0].reference_price == curve[2].reference_price


def test_a_single_level_fill_never_reports_negative_slippage():
    # Regression: vwap is quote_qty / base_qty, so a fill inside one level came
    # back at -1.17e-16 and made every "slippage never decreases" comparison lie.
    fill = Fill(
        side="buy",
        amount=1.0,
        unit="quote",
        base_qty=1.0,
        quote_qty=99.99999999999999,
        filled=1.0,
        complete=True,
        levels_consumed=1,
        reference_price=100.0,
    )
    assert fill.slippage == 0.0


def test_depth_summary_totals_both_sides():
    summary = depth_summary(standard_book())
    assert summary["bids"]["base"] == pytest.approx(16.2)
    assert summary["asks"]["base"] == pytest.approx(14.9)
    assert summary["bids"]["quote"] == pytest.approx(sum(BID_NOTIONALS))
    assert summary["asks"]["quote"] == pytest.approx(sum(ASK_NOTIONALS))
    assert summary["bids"]["levels"] == 5


def test_depth_summary_can_be_limited_to_the_top_levels():
    summary = depth_summary(standard_book(), 2)
    assert summary["bids"]["levels"] == 2
    assert summary["bids"]["quote"] == pytest.approx(sum(BID_NOTIONALS[:2]))


def test_depth_imbalance_is_the_bid_share_of_resting_value():
    summary = depth_summary(standard_book())
    total = sum(BID_NOTIONALS) + sum(ASK_NOTIONALS)
    assert summary["imbalance"] == pytest.approx(sum(BID_NOTIONALS) / total)


def test_depth_imbalance_is_none_for_an_empty_book():
    summary = depth_summary(parse_book(book_payload(bids=[], asks=[])))
    assert summary["imbalance"] is None


# --------------------------------------------------------------------------- #
# Trading-rule checking
# --------------------------------------------------------------------------- #


def btc_instrument(**overrides) -> Instrument:
    row = instrument_row("BTCUSDT", "BTC", "USDT", **overrides)
    return parse_instruments(instruments_payload([row]))["BTCUSDT"]


def codes(issues) -> set[str]:
    return {issue.code for issue in issues}


def test_a_compliant_order_raises_no_issue():
    issues = check_constraints(btc_instrument(), quantity=0.5, price=95_000.0, notional=47_500.0)
    assert issues == ()


def test_a_quantity_below_the_minimum_is_reported():
    issues = check_constraints(btc_instrument(), quantity=0.0000001)
    assert "min_quantity" in codes(issues)


def test_a_quantity_above_the_maximum_is_reported():
    issues = check_constraints(btc_instrument(), quantity=500.0)
    assert "max_quantity" in codes(issues)


def test_a_notional_below_the_minimum_is_reported():
    issues = check_constraints(btc_instrument(), quantity=0.5, price=1.0, notional=0.5)
    assert "min_notional" in codes(issues)


def test_a_notional_above_the_maximum_is_reported():
    issues = check_constraints(btc_instrument(), quantity=100.0, price=95_000.0, notional=9_500_000.0)
    assert "max_notional" in codes(issues)


def test_a_price_off_the_tick_grid_is_reported():
    issues = check_constraints(btc_instrument(), price=95_000.005)
    assert "tick_size" in codes(issues)


def test_a_price_on_the_tick_grid_is_accepted():
    assert check_constraints(btc_instrument(), price=95_000.01) == ()


def test_too_many_decimals_in_the_quantity_are_reported():
    issues = check_constraints(btc_instrument(), quantity=0.0001234)
    assert "quantity_precision" in codes(issues)


def test_a_quantity_at_the_precision_limit_is_accepted():
    assert check_constraints(btc_instrument(), quantity=0.000123) == ()


def test_a_halted_pair_is_reported_as_not_trading():
    issues = check_constraints(btc_instrument(status="PreLaunch"), quantity=0.5)
    assert "not_trading" in codes(issues)
    assert issues[0].params["status"] == "PreLaunch"


def test_a_market_order_is_checked_against_the_market_ceiling():
    instrument = btc_instrument(max_market_qty="10", max_qty="100")
    assert "max_quantity" in codes(
        check_constraints(instrument, quantity=50.0, market=True)
    )
    assert check_constraints(instrument, quantity=5.0, market=True) == ()


def test_several_rules_can_break_at_once():
    issues = check_constraints(btc_instrument(), quantity=0.0000001, price=1.001)
    assert {"min_quantity", "quantity_precision", "tick_size"} <= codes(issues)


def test_round_to_tick_rounds_a_buy_price_up():
    assert round_to_tick(95_000.005, 0.01, upward=True) == pytest.approx(95_000.01)


def test_round_to_tick_rounds_a_sell_price_down():
    assert round_to_tick(95_000.005, 0.01, upward=False) == pytest.approx(95_000.0)


def test_round_to_tick_leaves_a_price_that_already_sits_on_the_grid():
    assert round_to_tick(95_000.0, 0.01, upward=True) == pytest.approx(95_000.0)


def test_round_to_tick_returns_the_value_when_the_tick_is_useless():
    assert round_to_tick(95_000.1234, 0.0, upward=True) == 95_000.1234


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #


def test_err_builds_the_documented_envelope():
    payload = err("empty_symbol", "No pair was given.", symbol="BTCUSDT")
    assert payload == {
        "error": "empty_symbol",
        "message": "No pair was given.",
        "symbol": "BTCUSDT",
    }


def test_round_or_none_passes_none_through():
    assert round_or_none(None, 4) is None
    assert round_or_none(1.23456789, 4) == 1.2346


def test_fmt_pct_scales_a_fraction_to_percent():
    assert fmt_pct(0.0125, 4) == pytest.approx(1.25)
    assert fmt_pct(None) is None


def test_ms_to_iso_renders_an_iso_timestamp():
    assert ms_to_iso(1_700_000_000_000) == "2023-11-14T22:13:20Z"
    assert ms_to_iso(None) is None


def test_ttl_cache_serves_a_second_call_without_refetching():
    async def run():
        cache = TTLCache(max_entries=4)
        calls = []

        async def factory():
            calls.append(1)
            return "value"

        first = await cache.get_or_set("key", 60.0, factory)
        second = await cache.get_or_set("key", 60.0, factory)
        return first, second, calls

    first, second, calls = asyncio.run(run())
    assert first == second == "value"
    assert len(calls) == 1


# --------------------------------------------------------------------------- #
# Tool: get_order_book
# --------------------------------------------------------------------------- #


def test_get_order_book_returns_the_ladder_and_the_spread():
    data = call("get_order_book", {"symbol": "BTCUSDT", "depth": 5})
    assert data["symbol"] == "BTCUSDT"
    assert data["best_bid"] == 95_000.0
    assert data["best_ask"] == 95_010.0
    assert data["spread"] == pytest.approx(10.0)
    # spread_bps is rounded to four decimals on the way out.
    assert data["spread_bps"] == pytest.approx(10.0 / 95_005.0 * 10_000, abs=1e-4)
    assert len(data["bids"]) == 5
    assert len(data["asks"]) == 5
    assert data["bids"][0]["price"] == 95_000.0
    assert data["asks"][0]["price"] == 95_010.0


def test_get_order_book_labels_the_pair_from_the_instrument_list():
    data = call("get_order_book", {"symbol": "btcusdt"})
    assert data["symbol"] == "BTCUSDT"
    assert data["base_coin"] == "BTC"
    assert data["quote_coin"] == "USDT"
    assert data["tick_size"] == "0.01"


def test_get_order_book_counts_the_levels_it_returns():
    data = call("get_order_book", {"symbol": "BTCUSDT", "depth": 2})
    assert data["levels"] == {"requested": 2, "bids": 2, "asks": 2}
    assert len(data["bids"]) == 2


def test_get_order_book_reports_depth_and_imbalance():
    data = call("get_order_book", {"symbol": "BTCUSDT"})
    assert data["depth"]["bids"]["levels"] == 5
    assert data["depth"]["bids"]["quote"] == pytest.approx(sum(BID_NOTIONALS))
    assert 0.0 < data["depth"]["imbalance"] < 1.0


def test_get_order_book_rejects_a_blank_symbol():
    data = call("get_order_book", {"symbol": "   "})
    assert data["error"] == "empty_symbol"
    assert data["message"]


def test_get_order_book_rejects_a_symbol_with_spaces():
    data = call("get_order_book", {"symbol": "BTC USDT"})
    assert data["error"] == "invalid_symbol"
    assert "BTC USDT" in data["message"]


@pytest.mark.parametrize("depth", [0, -1, 1001, 5000])
def test_get_order_book_rejects_an_impossible_depth(depth):
    data = call("get_order_book", {"symbol": "BTCUSDT", "depth": depth})
    assert data["error"] == "invalid_depth"


def test_get_order_book_translates_an_unknown_symbol():
    client = make_client(bybit_handler(book=error_payload(10001, "Not supported symbols")))
    data = call("get_order_book", {"symbol": "NOPEUSDT"}, client=client)
    assert data["error"] == "unknown_symbol"
    assert "NOPEUSDT" in data["message"]


def test_get_order_book_translates_an_unknown_symbol_into_russian():
    client = make_client(bybit_handler(book=error_payload(10001, "Not supported symbols")))
    data = call("get_order_book", {"symbol": "NOPEUSDT"}, locale="ru", client=client)
    assert data["error"] == "unknown_symbol"
    assert "NOPEUSDT" in data["message"]
    assert data["message"] != MESSAGES["en"]["err.unknown_symbol"]


def test_get_order_book_explains_an_empty_book():
    client = make_client(bybit_handler(book=book_payload(bids=[], asks=[])))
    data = call("get_order_book", {"symbol": "BTCUSDT"}, client=client)
    assert data["error"] == "empty_book"
    assert "BTCUSDT" in data["message"]


def test_get_order_book_survives_a_failing_instrument_lookup():
    handler = bybit_handler(
        instruments=lambda symbol, params: error_payload(10016, "Service unavailable")
    )
    data = call("get_order_book", {"symbol": "BTCUSDT"}, client=make_client(handler))
    # The book is the answer; the pair labels are only decoration.
    assert data["best_bid"] == 95_000.0
    assert data["base_coin"] is None


def test_get_order_book_reports_a_network_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    data = call("get_order_book", {"symbol": "BTCUSDT"}, client=make_client(handler))
    assert data["error"] == "network_error"
    assert data["message"]


def test_get_order_book_reports_an_upstream_outage():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    data = call("get_order_book", {"symbol": "BTCUSDT"}, client=make_client(handler))
    assert data["error"] == "upstream_unavailable"
    assert data["message"]


def test_get_order_book_reports_an_upstream_rejection():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad request")

    data = call("get_order_book", {"symbol": "BTCUSDT"}, client=make_client(handler))
    assert data["error"] == "upstream_rejected"
    assert data["message"]


# --------------------------------------------------------------------------- #
# Tool: quote_market_order
# --------------------------------------------------------------------------- #


def test_a_buy_is_sized_in_usdt_by_default():
    data = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 1_000})
    assert data["amount_unit"] == "quote"
    assert data["quote_qty"] == pytest.approx(1_000.0)
    assert data["vwap"] == pytest.approx(95_010.0)


def test_a_sell_is_sized_in_coins_by_default():
    data = call("quote_market_order", {"symbol": "BTCUSDT", "side": "sell", "amount": 0.5})
    assert data["amount_unit"] == "base"
    assert data["base_qty"] == pytest.approx(0.5)
    assert data["quote_qty"] == pytest.approx(47_500.0)


def test_the_amount_unit_can_be_overridden():
    data = call(
        "quote_market_order",
        {"symbol": "BTCUSDT", "side": "sell", "amount": 47_500, "amount_unit": "quote"},
    )
    assert data["amount_unit"] == "quote"
    assert data["quote_qty"] == pytest.approx(47_500.0)
    assert data["base_qty"] == pytest.approx(0.5)


def test_a_quote_reports_the_touch_it_was_measured_against():
    buy = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 100})
    sell = call("quote_market_order", {"symbol": "BTCUSDT", "side": "sell", "amount": 0.1})
    assert buy["reference"] == "best_ask"
    assert buy["reference_price"] == 95_010.0
    assert sell["reference"] == "best_bid"
    assert sell["reference_price"] == 95_000.0


def test_a_quote_reports_slippage_in_three_forms():
    data = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 100_000})
    assert data["slippage"] == pytest.approx(data["slippage_bps"] / 10_000.0, rel=1e-9)
    assert data["slippage_percent"] == pytest.approx(data["slippage"] * 100.0, rel=1e-5)
    assert data["slippage"] > 0.0


def test_a_quote_includes_the_snapshot_it_prices_against():
    data = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 1_000})
    book = data["book"]
    assert book["best_bid"] == 95_000.0
    assert book["best_ask"] == 95_010.0
    assert book["levels"] == {"bids": 5, "asks": 5}
    assert book["timestamp"].endswith("Z")


def test_a_complete_quote_suggests_a_limit_price_on_the_tick_grid():
    data = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 100_000})
    assert data["complete"] is True
    assert data["suggested_limit_price"] == pytest.approx(95_020.0)


def test_a_partial_quote_explains_itself_and_offers_no_limit_price():
    data = call(
        "quote_market_order",
        {"symbol": "BTCUSDT", "side": "buy", "amount": 5_000_000},
    )
    assert data["complete"] is False
    assert data["message"]
    assert "suggested_limit_price" not in data
    assert data["filled"] < 5_000_000.0


def test_a_quote_reports_how_deep_it_had_to_dig():
    shallow = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 1_000})
    deep = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 100_000})
    assert shallow["levels_consumed"] == 1
    assert deep["levels_consumed"] == 2


def test_a_quote_rejects_an_unknown_side():
    data = call("quote_market_order", {"symbol": "BTCUSDT", "side": "short", "amount": 100})
    assert data["error"] == "invalid_side"
    assert "short" in data["message"]


@pytest.mark.parametrize("amount", [0, -5])
def test_a_quote_rejects_a_non_positive_amount(amount):
    data = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": amount})
    assert data["error"] in {"invalid_amount", "empty_amount"}


def test_a_quote_rejects_an_unknown_amount_unit():
    data = call(
        "quote_market_order",
        {"symbol": "BTCUSDT", "side": "buy", "amount": 100, "amount_unit": "satoshis"},
    )
    assert data["error"] == "invalid_amount_unit"


def test_a_quote_rejects_an_impossible_depth():
    data = call(
        "quote_market_order",
        {"symbol": "BTCUSDT", "side": "buy", "amount": 100, "max_levels": 0},
    )
    assert data["error"] == "invalid_max_levels"


def test_a_quote_rejects_an_unknown_pair_with_a_localized_message():
    client = make_client(bybit_handler(book=error_payload(10001, "Not supported symbols")))
    data = call("quote_market_order", {"symbol": "NOPEUSDT", "side": "buy", "amount": 100}, client=client)
    assert data["error"] == "unknown_symbol"
    assert "search_symbols" in data["message"]


def test_a_quote_on_an_empty_book_is_an_error_not_a_zero_price():
    client = make_client(bybit_handler(book=book_payload(bids=[], asks=[])))
    data = call(
        "quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 100}, client=client
    )
    assert data["error"] == "empty_book"


# --------------------------------------------------------------------------- #
# Tool: get_slippage_curve
# --------------------------------------------------------------------------- #


def test_the_curve_returns_one_point_per_size():
    data = call(
        "get_slippage_curve",
        {"symbol": "BTCUSDT", "side": "buy", "amounts": [1_000, 100_000, 500_000]},
    )
    assert len(data["points"]) == 3
    assert [point["amount"] for point in data["points"]] == [1_000.0, 100_000.0, 500_000.0]
    assert data["complete_points"] == 3


def test_the_curve_shows_slippage_growing_with_size():
    data = call(
        "get_slippage_curve",
        {"symbol": "BTCUSDT", "side": "buy", "amounts": [1_000, 50_000, 300_000]},
    )
    slips = [point["slippage_bps"] for point in data["points"]]
    # 1 000 USDT fits inside the touch, 50 000 crosses into the second level,
    # and 300 000 reaches the third, so the cost has to keep rising.
    assert slips[0] == pytest.approx(0.0, abs=1e-6)
    assert slips[0] < slips[1] < slips[2]
    assert [point["levels_consumed"] for point in data["points"]] == [1, 2, 3]


def test_the_curve_reports_the_shared_snapshot_once():
    data = call(
        "get_slippage_curve", {"symbol": "BTCUSDT", "side": "sell", "amounts": [1, 2]}
    )
    assert data["book"]["best_bid"] == 95_000.0
    assert data["reference_price"] == 95_000.0
    assert "book" not in data["points"][0]


def test_the_curve_flags_the_points_that_could_not_fill():
    data = call(
        "get_slippage_curve",
        {"symbol": "BTCUSDT", "side": "buy", "amounts": [100_000, 5_000_000]},
    )
    assert data["points"][0]["complete"] is True
    assert data["points"][1]["complete"] is False
    assert data["complete_points"] == 1


def test_the_curve_rejects_an_empty_list():
    data = call("get_slippage_curve", {"symbol": "BTCUSDT", "side": "buy", "amounts": []})
    assert data["error"] == "empty_amounts"


def test_the_curve_rejects_more_sizes_than_it_can_price():
    data = call(
        "get_slippage_curve",
        {"symbol": "BTCUSDT", "side": "buy", "amounts": [float(n) for n in range(1, 14)]},
    )
    assert data["error"] == "too_many_amounts"
    assert data["count"] == 13


def test_the_curve_rejects_a_negated_size():
    data = call(
        "get_slippage_curve", {"symbol": "BTCUSDT", "side": "buy", "amounts": [100, -1]}
    )
    assert data["error"] == "invalid_amount"
    # The schema coerces the list to floats before the tool sees it.
    assert float(data["value"]) == -1.0


def test_the_curve_keeps_the_order_of_the_requested_sizes():
    data = call(
        "get_slippage_curve",
        {"symbol": "BTCUSDT", "side": "buy", "amounts": [500_000, 1_000]},
    )
    assert [point["amount"] for point in data["points"]] == [500_000.0, 1_000.0]
    assert data["points"][0]["slippage_bps"] > data["points"][1]["slippage_bps"]


# --------------------------------------------------------------------------- #
# Tool: check_order_constraints
# --------------------------------------------------------------------------- #


def test_a_valid_order_says_so():
    data = call("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 0.5, "price": 95_000})
    assert data["valid"] is True
    assert data["issues"] == []
    assert data["message"] == MESSAGES["en"]["msg.no_issues"]


def test_the_tool_echoes_the_rules_it_checked_against():
    data = call("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 0.5})
    rules = data["rules"]
    assert rules["min_order_qty"] == 0.000001
    assert rules["max_order_qty"] == 100.0
    assert rules["tick_size"] == "0.01"
    assert rules["quantity_step"] == "0.000001"
    assert rules["price_decimals"] == 2


def test_the_tool_computes_the_notional_when_a_price_is_given():
    data = call("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 0.5, "price": 95_000})
    assert data["notional"] == pytest.approx(47_500.0)


def test_the_tool_leaves_the_notional_empty_without_a_price():
    data = call("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 0.5})
    assert data["notional"] is None
    assert data["price"] is None


def test_the_tool_renders_a_broken_rule_with_its_limit():
    data = call("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 0.0000001})
    assert data["valid"] is False
    issue = next(item for item in data["issues"] if item["code"] == "min_quantity")
    assert issue["minimum"] == 0.000001
    assert issue["message"]
    assert data["message"] is None


def test_the_tool_reports_an_unknown_pair_distinctly():
    client = make_client(bybit_handler(instruments=instruments_payload([
        instrument_row("ETHUSDT", "ETH", "USDT")
    ])))
    data = call(
        "check_order_constraints", {"symbol": "BTCUSDT", "quantity": 1}, client=client
    )
    assert data["error"] == "unknown_symbol"


def test_the_tool_reports_an_upstream_failure_rather_than_an_unknown_pair():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    data = call(
        "check_order_constraints",
        {"symbol": "BTCUSDT", "quantity": 1},
        client=make_client(handler),
    )
    assert data["error"] == "network_error"


def test_the_tool_rejects_a_zero_quantity():
    data = call("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 0})
    assert data["error"] == "invalid_quantity"


def test_the_tool_rejects_a_negative_price():
    data = call("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 1, "price": -1})
    assert data["error"] == "invalid_price"


def test_the_tool_localizes_the_broken_rule():
    data = call(
        "check_order_constraints",
        {"symbol": "BTCUSDT", "quantity": 0.0000001},
        locale="ru",
    )
    issue = next(item for item in data["issues"] if item["code"] == "min_quantity")
    assert issue["message"] != MESSAGES["en"]["issue.min_quantity"]
    assert "0.000001" in issue["message"]


# --------------------------------------------------------------------------- #
# Tool: search_symbols
# --------------------------------------------------------------------------- #


def test_search_finds_a_pair_by_its_base_coin():
    data = call("search_symbols", {"query": "ETH"})
    found = {entry["symbol"] for entry in data["symbols"]}
    assert found == {"ETHUSDT", "ETHUSDC"}
    assert data["matches"] == 2


def test_search_prefers_an_exact_pair_name():
    data = call("search_symbols", {"query": "SOLBTC"})
    assert data["symbols"][0]["symbol"] == "SOLBTC"


def test_search_prefers_the_base_coin_over_a_substring_of_another_name():
    data = call("search_symbols", {"query": "BTC"})
    symbols = [entry["symbol"] for entry in data["symbols"]]
    assert symbols[0] == "BTCUSDT"
    assert "SOLBTC" in symbols


def test_search_can_filter_by_quote_coin():
    data = call("search_symbols", {"query": "ETH", "quote_coin": "usdc"})
    assert [entry["symbol"] for entry in data["symbols"]] == ["ETHUSDC"]
    assert data["quote_coin"] == "USDC"


def test_search_returns_nothing_for_a_miss_and_says_so():
    data = call("search_symbols", {"query": "ZZZZ"})
    assert data["symbols"] == []
    assert data["matches"] == 0
    assert "ZZZZ" in data["message"]


def test_search_honours_the_limit():
    data = call("search_symbols", {"limit": 2})
    assert data["returned"] == 2
    assert len(data["symbols"]) == 2


def test_search_rejects_a_zero_limit():
    data = call("search_symbols", {"limit": 0})
    assert data["error"] == "invalid_max_results"


def test_search_rejects_a_limit_above_the_cap():
    data = call("search_symbols", {"limit": 101})
    assert data["error"] == "invalid_max_results"


def test_search_ranks_by_turnover_when_it_knows_them():
    handler = bybit_handler(
        tickers=tickers_payload([
            ticker_row("BTCUSDT", turnover="1000000"),
            ticker_row("ETHUSDT", turnover="9000000"),
            ticker_row("ETHUSDC", turnover="500000"),
        ])
    )
    data = call("search_symbols", {"query": "ETH"}, client=make_client(handler))
    assert [entry["symbol"] for entry in data["symbols"]] == ["ETHUSDT", "ETHUSDC"]
    assert data["ranked_by"] == "24h turnover"


def test_search_still_works_without_the_ticker_endpoint():
    handler = bybit_handler(
        tickers=lambda symbol, params: error_payload(10016, "Service unavailable")
    )
    data = call("search_symbols", {"query": "ETH"}, client=make_client(handler))
    assert len(data["symbols"]) == 2
    assert data["ranked_by"] == "symbol name"
    assert "turnover_24h" not in data["symbols"][0]


def test_search_reports_turnover_when_it_has_it():
    data = call("search_symbols", {"query": "BTCUSDT"})
    entry = data["symbols"][0]
    assert entry["turnover_24h"] == 1_000_000.0
    assert entry["last_price"] == 95_000.0
    assert entry["change_24h"] == 0.01


def test_search_reports_a_failing_instrument_list():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="down")

    data = call("search_symbols", {}, client=make_client(handler))
    assert data["error"] == "upstream_unavailable"


def test_search_merges_paginated_instrument_pages():
    page_one = instruments_payload(
        [instrument_row("AAAUSDT", "AAA", "USDT")], cursor="page-2"
    )
    page_two = instruments_payload([instrument_row("BBBUSDT", "BBB", "USDT")])
    handler = bybit_handler(instruments={"": page_one, "page-2": page_two})
    data = call("search_symbols", {}, client=make_client(handler))
    assert data["scanned"] == 2
    assert {entry["symbol"] for entry in data["symbols"]} == {"AAAUSDT", "BBBUSDT"}


# --------------------------------------------------------------------------- #
# Caching
# --------------------------------------------------------------------------- #


def test_the_book_is_reused_within_its_ttl():
    calls: list[httpx.Request] = []
    client = make_client(bybit_handler(calls=calls), book_ttl=60.0)

    async def run():
        first = await client.book("BTCUSDT", 25)
        second = await client.book("BTCUSDT", 25)
        return first, second

    first, second = asyncio.run(run())
    books = [request for request in calls if request.url.path.endswith("/orderbook")]
    assert len(books) == 1
    assert first.symbol == second.symbol


def test_a_different_depth_is_a_different_cache_entry():
    calls: list[httpx.Request] = []
    client = make_client(bybit_handler(calls=calls), book_ttl=60.0)

    async def run():
        await client.book("BTCUSDT", 25)
        await client.book("BTCUSDT", 100)

    asyncio.run(run())
    books = [request for request in calls if request.url.path.endswith("/orderbook")]
    assert len(books) == 2


def test_the_request_always_states_the_depth():
    calls: list[httpx.Request] = []
    client = make_client(bybit_handler(calls=calls))

    async def run():
        await client.book("BTCUSDT", 25)

    asyncio.run(run())
    # Bybit defaults to limit=1, which would silently make every VWAP equal to
    # the best price, so the parameter must never be omitted.
    assert "limit=25" in str(calls[0].url)


def test_the_instrument_list_is_fetched_once_for_many_tools():
    calls: list[httpx.Request] = []
    client = make_client(bybit_handler(calls=calls), instruments_ttl=60.0)

    async def run():
        await client.instrument("BTCUSDT")
        await client.instrument("ETHUSDT")

    asyncio.run(run())
    listings = [request for request in calls if request.url.path.endswith("/instruments-info")]
    assert len(listings) == 1


def test_the_client_uppercases_the_symbol_before_sending_it():
    calls: list[httpx.Request] = []
    client = make_client(bybit_handler(calls=calls))

    async def run():
        return await client.book("btcusdt", 25)

    book = asyncio.run(run())
    assert book.symbol == "BTCUSDT"
    assert "symbol=BTCUSDT" in str(calls[0].url)


def test_the_client_refuses_a_symbol_it_cannot_normalise():
    client = make_client()

    async def run():
        return await client.book("   ", 25)

    with pytest.raises(BybitError) as caught:
        asyncio.run(run())
    assert caught.value.code == "invalid_symbol"


def test_instrument_safe_swallows_an_upstream_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client = make_client(handler)

    async def run():
        return await client.instrument_safe("BTCUSDT")

    assert asyncio.run(run()) is None


def test_tickers_safe_swallows_an_upstream_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client = make_client(handler)

    async def run():
        return await client.tickers_safe()

    assert asyncio.run(run()) == {}


# --------------------------------------------------------------------------- #
# Server surface
# --------------------------------------------------------------------------- #


def test_the_server_exposes_exactly_the_five_documented_tools():
    assert tool_names() == [
        "get_order_book",
        "quote_market_order",
        "get_slippage_curve",
        "check_order_constraints",
        "search_symbols",
    ]


def test_every_tool_is_marked_read_only_and_open_world():
    for name, spec in tool_specs().items():
        annotations = spec.annotations
        assert annotations is not None, name
        assert annotations.readOnlyHint is True, name
        assert annotations.openWorldHint is True, name


def test_every_tool_has_a_title_and_a_description():
    for name, spec in tool_specs().items():
        assert spec.title, name
        assert spec.description and len(spec.description) > 80, name


def test_every_tool_parameter_is_documented_in_the_schema():
    for name, spec in tool_specs().items():
        properties = (spec.inputSchema or {}).get("properties", {})
        assert properties, name
        for parameter, schema in properties.items():
            assert schema.get("description"), f"{name}.{parameter}"


def test_no_tool_accepts_arbitrary_arguments():
    for name, spec in tool_specs().items():
        assert (spec.inputSchema or {}).get("additionalProperties") is not True, name


def test_the_required_arguments_are_marked_required():
    schema = tool_specs()["quote_market_order"].inputSchema
    assert set(schema["required"]) == {"symbol", "side", "amount"}
    assert "amount_unit" not in schema["required"]


def test_the_server_carries_instructions_for_the_model():
    async def run():
        server = __import__("mcp_vwap_slippage.server", fromlist=["build_server"]).build_server(
            Locale("en"), standard_client()
        )
        return server

    server = asyncio.run(run())
    assert "VWAP" in (server.instructions or "")


def test_the_tools_answer_through_a_real_session():
    raw = call_raw("get_order_book", {"symbol": "BTCUSDT", "depth": 1})
    assert raw.isError in (False, None)
    assert result_data(raw)["best_bid"] == 95_000.0


# --------------------------------------------------------------------------- #
# i18n
# --------------------------------------------------------------------------- #


def test_every_locale_defines_the_same_keys():
    baseline = set(MESSAGES["en"])
    for code in SUPPORTED_LOCALES:
        keys = set(MESSAGES[code])
        assert keys == baseline, (
            code,
            f"missing={sorted(baseline - keys)}",
            f"extra={sorted(keys - baseline)}",
        )


def test_no_translation_is_empty():
    for code, table in MESSAGES.items():
        for key, value in table.items():
            assert value.strip(), f"{code}.{key}"


def test_every_translation_keeps_the_placeholders_of_the_english_one():
    placeholder = re.compile(r"\{(\w+)\}")
    for key, english in MESSAGES["en"].items():
        expected = set(placeholder.findall(english))
        for code in SUPPORTED_LOCALES:
            found = set(placeholder.findall(MESSAGES[code][key]))
            assert found == expected, f"{code}.{key}: expected {expected}, got {found}"


def _package_source() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(PACKAGE.glob("*.py"))
    )


def _referenced_codes() -> tuple[set[str], set[str]]:
    """Error and issue codes the package can actually emit.

    Collected from the literals at the raise sites. Three codes are decided at
    runtime by ``_classify`` (from Bybit's free-text ``retMsg``), so they are
    added by hand below.
    """
    text = _package_source()
    error_codes: set[str] = set()
    for pattern in (
        r'(?:BybitError|UpstreamError|_BadInput)\(\s*"([a-z_]+)"',
        r'err\(\s*"([a-z_]+)"',
        r"_count_arg\([^,]+,\s*\"([a-z_]+)\"",
        r"raise _BadInput\(\s*[a-z]+\s*,\s*\"([a-z_]+)\"",
    ):
        error_codes |= set(re.findall(pattern, text))
    error_codes |= {"unknown_symbol", "missing_param", "invalid_limit", "upstream_rejected"}
    issue_codes = set(re.findall(r'Issue\(\s*"([a-z_]+)"', text))
    return error_codes, issue_codes


def test_every_error_code_the_package_can_emit_is_translated():
    error_codes, _ = _referenced_codes()
    for code in sorted(error_codes):
        assert f"err.{code}" in MESSAGES["en"], code


def test_every_issue_code_the_package_can_emit_is_translated():
    _, issue_codes = _referenced_codes()
    for code in sorted(issue_codes):
        assert f"issue.{code}" in MESSAGES["en"], code


def test_no_translation_key_is_left_unused():
    text = _package_source()
    error_codes, issue_codes = _referenced_codes()
    used = {f"err.{code}" for code in error_codes}
    used |= {f"issue.{code}" for code in issue_codes}
    used |= {f"msg.{code}" for code in re.findall(r'loc\.t\(\s*"msg\.([a-z_]+)"', text)}
    used |= set(re.findall(r'loc\.t\(\s*"(tool\.[a-z_]+\.[a-z_]+)"', text))
    used |= {f"param.{code}" for code in re.findall(r'described\(\s*"param\.([a-z_]+)"', text)}
    used.add("server.instructions")
    assert set(MESSAGES["en"]) == used, sorted(set(MESSAGES["en"]) ^ used)


def test_locale_falls_back_to_english_for_a_missing_key():
    locale = Locale("ru")
    assert locale.t("does.not.exist") == "does.not.exist"
    assert locale.t("err.empty_symbol")


def test_locale_returns_the_key_when_nothing_matches():
    assert Locale("en").t("no.such.key") == "no.such.key"


def test_locale_formats_placeholders():
    text = Locale("en").t("err.invalid_side", side="hold")
    assert "hold" in text


def test_locale_tolerates_an_unused_placeholder():
    assert Locale("en").t("err.empty_symbol", side="irrelevant")


def test_detect_locale_reads_posix_locale_strings():
    assert detect_locale(("ru_RU.UTF-8",)) == "ru"
    assert detect_locale(("es-419",)) == "es"
    assert detect_locale(("EN",)) == "en"


def test_detect_locale_defaults_to_english():
    assert detect_locale(()) == DEFAULT_LOCALE
    assert detect_locale((None, "", "  ")) == DEFAULT_LOCALE
    assert detect_locale(("de_DE",)) == DEFAULT_LOCALE


def test_an_unsupported_locale_code_falls_back_to_english():
    assert Locale("xx").code == DEFAULT_LOCALE
    assert Locale("de").code == DEFAULT_LOCALE


def test_the_russian_server_speaks_russian():
    specs = tool_specs(locale="ru")
    assert specs["quote_market_order"].title == MESSAGES["ru"]["tool.quote_market_order.title"]
    assert specs["quote_market_order"].description != specs["quote_market_order"].title


def test_the_spanish_server_speaks_spanish():
    specs = tool_specs(locale="es")
    assert specs["get_order_book"].title == MESSAGES["es"]["tool.get_order_book.title"]


def test_a_russian_quote_answers_in_russian():
    data = call(
        "quote_market_order",
        {"symbol": "BTCUSDT", "side": "buy", "amount": 5_000_000},
        locale="ru",
    )
    assert data["message"] != MESSAGES["en"]["msg.partial_fill"]
    assert "VWAP" in data["message"]


def test_every_supported_locale_builds_a_server():
    for code in SUPPORTED_LOCALES:
        assert len(tool_names(locale=code)) == 5


# --------------------------------------------------------------------------- #
# End-to-end wiring inside the process
# --------------------------------------------------------------------------- #


def test_a_full_session_of_calls_leaves_no_state_behind():
    async def run():
        async with session() as connected:
            first = result_data(await connected.call_tool("get_order_book", {"symbol": "BTCUSDT"}))
            second = result_data(
                await connected.call_tool(
                    "quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 1000}
                )
            )
            third = result_data(
                await connected.call_tool("search_symbols", {"query": "BTC"})
            )
            return first, second, third

    first, second, third = asyncio.run(run())
    assert first["best_bid"] == second["book"]["best_bid"]
    assert third["symbols"][0]["symbol"] == "BTCUSDT"


def test_a_quote_and_a_curve_agree_about_the_same_size():
    quote = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 250_000})
    curve = call("get_slippage_curve", {"symbol": "BTCUSDT", "side": "buy", "amounts": [250_000]})
    point = curve["points"][0]
    assert point["vwap"] == pytest.approx(quote["vwap"], rel=1e-9)
    assert point["slippage_bps"] == pytest.approx(quote["slippage_bps"], rel=1e-6)


def test_a_quote_that_passes_the_rules_also_fills():
    quote = call("quote_market_order", {"symbol": "BTCUSDT", "side": "buy", "amount": 100_000})
    check = call(
        "check_order_constraints",
        {
            "symbol": "BTCUSDT",
            "quantity": quote["base_qty"],
            "price": quote["suggested_limit_price"],
        },
    )
    # A VWAP-derived quantity is rarely exactly on the lot grid, so the only
    # assertion that matters is that the notional clears the minimum.
    assert check["rules"]["min_order_amt"] == 1.0
    assert check["notional"] >= 1.0
