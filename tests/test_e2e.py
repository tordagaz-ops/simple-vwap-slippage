"""End-to-end tests: spawn the server and speak JSON-RPC to it over stdio.

These do not import the package at all. They start ``python -m
mcp_vwap_slippage`` the way a real client would and check the bytes on the
wire, so a packaging mistake, a missing entry point or a duplicated log line
on stdout fails here rather than in someone's editor.

Tests that need Bybit are marked ``live``.
"""

from __future__ import annotations

import json

import pytest

from .mcp_stdio import StdioServer

pytestmark = [pytest.mark.e2e, pytest.mark.live]

TOOLS = [
    "get_order_book",
    "quote_market_order",
    "get_slippage_curve",
    "check_order_constraints",
    "search_symbols",
]


def unwrap(payload: dict) -> dict:
    """Tools return a dict, which FastMCP wraps as ``{"result": {...}}``."""
    if isinstance(payload, dict) and set(payload) == {"result"}:
        inner = payload["result"]
        if isinstance(inner, dict):
            return inner
    return payload


@pytest.fixture(scope="module")
def handshake():
    """One connection, kept open, whose ``initialize`` reply is inspected."""
    with StdioServer() as running:
        reply = running.initialize()
        yield running, reply


@pytest.fixture(scope="module")
def server():
    with StdioServer() as running:
        running.initialize()
        yield running


@pytest.fixture(scope="module")
def russian_server():
    with StdioServer(env={"MCP_LOCALE": "ru"}) as running:
        running.initialize()
        yield running


# --------------------------------------------------------------------------- #
# Protocol
# --------------------------------------------------------------------------- #


def test_the_handshake_names_the_server(handshake):
    _, reply = handshake
    result = reply["result"]
    assert result["serverInfo"]["name"] == "simple-vwap-slippage"
    assert result["protocolVersion"]


def test_the_handshake_advertises_tools(handshake):
    _, reply = handshake
    assert "tools" in reply["result"]["capabilities"]


def test_the_server_lists_its_five_tools(server):
    names = [tool["name"] for tool in server.list_tools()]
    assert names == TOOLS


def test_every_tool_carries_its_schema_over_the_wire(server):
    for tool in server.list_tools():
        assert tool["title"], tool["name"]
        assert tool["description"], tool["name"]
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["properties"], tool["name"]


def test_every_tool_is_annotated_read_only(server):
    for tool in server.list_tools():
        annotations = tool.get("annotations") or {}
        assert annotations.get("readOnlyHint") is True, tool["name"]
        assert annotations.get("openWorldHint") is True, tool["name"]


def test_an_unknown_tool_is_a_protocol_error(server):
    response = server.request("tools/call", {"name": "nope", "arguments": {}})
    assert "error" in response or response.get("result", {}).get("isError") is True


def test_a_tool_error_is_returned_as_a_readable_payload(server):
    result = server.call_tool("get_order_book", {"symbol": "   "})
    payload = unwrap(
        result.get("structuredContent") or json.loads(result["content"][0]["text"])
    )
    assert payload["error"] == "empty_symbol"
    assert payload["message"]


def test_a_blank_symbol_never_reaches_the_network(server):
    # If validation ran after the request this would time out or 5xx; the point
    # is that it is decided locally and instantly.
    payload = unwrap(
        server.payload("quote_market_order", {"symbol": "", "side": "buy", "amount": 1})
    )
    assert payload["error"] == "empty_symbol"


def test_the_locale_env_var_changes_the_language(server, russian_server):
    titles = {tool["name"]: tool["title"] for tool in russian_server.list_tools()}
    english = {tool["name"]: tool["title"] for tool in server.list_tools()}
    assert titles["get_order_book"] != english["get_order_book"]


def test_the_server_answers_in_russian_when_asked(russian_server):
    payload = unwrap(
        russian_server.payload(
            "quote_market_order", {"symbol": "  ", "side": "buy", "amount": 1}
        )
    )
    assert payload["error"] == "empty_symbol"
    assert any("\u0400" <= ch <= "\u04ff" for ch in payload["message"])


def test_the_schema_localizes_parameter_descriptions(russian_server):
    tool = next(item for item in russian_server.list_tools() if item["name"] == "search_symbols")
    description = tool["inputSchema"]["properties"]["query"]["description"]
    assert any("\u0400" <= ch <= "\u04ff" for ch in description)


def test_a_missing_required_argument_is_reported(server):
    response = server.request("tools/call", {"name": "quote_market_order", "arguments": {}})
    assert "error" in response or response["result"].get("isError") is True


def test_the_server_closes_cleanly():
    with StdioServer() as running:
        running.initialize()
    # __exit__ closes stdin and waits; a hang here would fail the suite timeout.


# --------------------------------------------------------------------------- #
# Live: the real Bybit book
# --------------------------------------------------------------------------- #


@pytest.mark.live
def test_live_order_book_has_a_sane_spread(server):
    payload = unwrap(server.payload("get_order_book", {"symbol": "BTCUSDT", "depth": 5}))
    assert "error" not in payload, payload
    assert payload["best_bid"] > 0
    assert payload["best_ask"] > payload["best_bid"]
    assert len(payload["bids"]) == 5
    assert len(payload["asks"]) == 5
    assert payload["base_coin"] == "BTC"
    assert payload["quote_coin"] == "USDT"


@pytest.mark.live
def test_live_quote_lands_between_the_touch_and_the_deepest_level(server):
    payload = unwrap(
        server.payload(
            "quote_market_order",
            {"symbol": "BTCUSDT", "side": "buy", "amount": 1000, "max_levels": 50},
        )
    )
    assert "error" not in payload, payload
    assert payload["book"]["best_ask"] <= payload["vwap"] <= payload["worst_price"]
    assert payload["slippage"] >= 0
    assert payload["complete"] is True


@pytest.mark.live
def test_live_slippage_grows_with_size(server):
    payload = unwrap(
        server.payload(
            "get_slippage_curve",
            {"symbol": "BTCUSDT", "side": "buy", "amounts": [100, 100_000, 1_000_000]},
        )
    )
    assert "error" not in payload, payload
    slips = [point["slippage_bps"] for point in payload["points"]]
    assert slips[0] <= slips[1] <= slips[2]


@pytest.mark.live
def test_live_constraints_accept_a_tiny_order(server):
    payload = unwrap(
        server.payload("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 0.001})
    )
    assert "error" not in payload, payload
    assert payload["valid"] is True, payload["issues"]
    assert payload["rules"]["min_order_qty"] > 0


@pytest.mark.live
def test_live_constraints_reject_a_nonsense_quantity(server):
    payload = unwrap(
        server.payload("check_order_constraints", {"symbol": "BTCUSDT", "quantity": 1e-9})
    )
    assert "error" not in payload, payload
    assert payload["valid"] is False
    assert "min_quantity" in {issue["code"] for issue in payload["issues"]}


@pytest.mark.live
def test_live_search_finds_bitcoin(server):
    payload = unwrap(server.payload("search_symbols", {"query": "BTC", "limit": 5}))
    assert "error" not in payload, payload
    assert payload["scanned"] > 100
    assert payload["symbols"][0]["symbol"] == "BTCUSDT"


@pytest.mark.live
def test_live_an_unknown_pair_is_explained(server):
    payload = unwrap(server.payload("get_order_book", {"symbol": "NOTACOINUSDT"}))
    assert payload["error"] == "unknown_symbol"
    assert "search_symbols" in payload["message"]


@pytest.mark.live
def test_live_a_sell_is_priced_off_the_bid(server):
    payload = unwrap(
        server.payload("quote_market_order", {"symbol": "ETHUSDT", "side": "sell", "amount": 0.5})
    )
    assert "error" not in payload, payload
    assert payload["reference"] == "best_bid"
    assert payload["vwap"] <= payload["reference_price"]
